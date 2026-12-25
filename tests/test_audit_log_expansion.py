"""詳細監査ログ拡張（Step 3-⑬）のテスト。

- 追加イベント種別（voice / thread / emoji / invite / nickname / scheduled_event）の設定検証と既定 OFF
- 実行者照合の補助（複数候補・取得上限・招待コード照合）
- 各追加イベントの記録条件（種別 OFF・除外チャンネル・Bot・変化なし）
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import discord
import pytest

from services import logging as audit_service

GUILD = 111
LOG_CHANNEL = 999


def _guild() -> SimpleNamespace:
    return SimpleNamespace(
        id=GUILD,
        name="テストサーバー",
        unavailable=False,
        member_count=3,
        owner=None,
        owner_id=1,
        me=SimpleNamespace(id=9999),
    )


async def _enable(db, categories: list[str]) -> None:
    await audit_service.save_config(
        db, GUILD, updated_by=7, log_channel_id=LOG_CHANNEL, enabled=True, event_categories=categories
    )


async def _capture(bot, db, monkeypatch, categories: list[str]):
    await _enable(db, categories)
    cog = bot.get_cog("AuditLogging")
    events: list[audit_service.LogEvent] = []

    async def fake_emit(guild, config, event, **kwargs):
        events.append(event)

    async def no_actor(*_args, **_kwargs):
        return audit_service.ActorResolution()

    monkeypatch.setattr(cog, "_emit", fake_emit)
    monkeypatch.setattr(cog, "_resolve_actor", no_actor)
    return cog, events


# --------------------------------------------------------------------------- #
# 設定（追加で記録する種別）
# --------------------------------------------------------------------------- #
def test_normalize_event_categories_validates_and_orders():
    assert audit_service.normalize_event_categories(None) == []
    assert audit_service.normalize_event_categories([]) == []
    assert audit_service.normalize_event_categories(["invite", "voice", "invite"]) == ["voice", "invite"]
    assert audit_service.normalize_event_categories([" VOICE "]) == ["voice"]
    for bad in ("voice", {"voice": True}, [1], ["unknown"], [True], b"voice"):
        with pytest.raises(ValueError):
            audit_service.normalize_event_categories(bad)
    assert audit_service.describe_event_categories([]) == "なし"
    assert "ボイス" in audit_service.describe_event_categories(["voice"])


async def test_event_categories_default_off_and_save_changes(db):
    config = await audit_service.get_config(db, GUILD)
    assert config.event_categories == []
    assert config.category_enabled("voice") is False

    saved, changes = await audit_service.save_config(
        db, GUILD, updated_by=7, log_channel_id=LOG_CHANNEL, enabled=True, event_categories=["thread", "voice"]
    )
    assert saved.event_categories == ["voice", "thread"]
    assert changes["event_categories"] == {"old": [], "new": ["voice", "thread"]}
    assert saved.category_enabled("voice") is True and saved.category_enabled("invite") is False

    # 変化が無ければ書き込まない。
    same, no_changes = await audit_service.save_config(db, GUILD, updated_by=8, event_categories=["voice", "thread"])
    assert no_changes == {}
    assert same.updated_by == 7

    with pytest.raises(ValueError):
        await audit_service.save_config(db, GUILD, updated_by=7, event_categories=["unknown"])

    reloaded = await audit_service.get_config(db, GUILD)
    assert reloaded.event_categories == ["voice", "thread"]


# --------------------------------------------------------------------------- #
# 実行者照合（複数候補の理由・招待コード）
# --------------------------------------------------------------------------- #
def _candidate(**kwargs) -> dict:
    base = {
        "action": "kick",
        "target_id": 10,
        "code": None,
        "created_at": datetime.now(UTC).isoformat(),
        "user_id": 77,
        "user_name": "モデレーター",
        "count": None,
    }
    base.update(kwargs)
    return base


def test_resolve_audit_actor_reports_why_it_could_not_identify():
    now = datetime.now(UTC)
    single = audit_service.resolve_audit_actor(
        [_candidate()], action="kick", target_id=10, happened_at=now, complete=True
    )
    assert single.actor_id == 77 and single.actor_name == "モデレーター" and single.note is None

    multiple = audit_service.resolve_audit_actor(
        [_candidate(), _candidate(user_id=88)], action="kick", target_id=10, happened_at=now
    )
    assert multiple.actor_id is None
    assert multiple.note is not None and "複数（2 件）" in multiple.note

    incomplete = audit_service.resolve_audit_actor(
        [_candidate()], action="kick", target_id=10, happened_at=now, complete=False
    )
    assert incomplete.actor_id is None and incomplete.note is not None and "取得上限" in incomplete.note

    nothing = audit_service.resolve_audit_actor([], action="kick", target_id=10, happened_at=now)
    assert nothing.actor_id is None and nothing.note is None


def test_audit_actor_can_match_invites_by_code_without_target_id():
    now = datetime.now(UTC)
    candidate = _candidate(action="invite_create", target_id=None, code="abc123", user_id=55, user_name="招待者")
    match = audit_service.select_audit_actor(
        [candidate], action="invite_create", target_id=None, code="abc123", happened_at=now
    )
    assert match is not None and match["user_id"] == 55
    # コードが違う・コードも ID も無い場合は誰も選ばない。
    assert (
        audit_service.select_audit_actor(
            [candidate], action="invite_create", target_id=None, code="other", happened_at=now
        )
        is None
    )
    assert (
        audit_service.select_audit_actor([candidate], action="invite_create", target_id=None, happened_at=now) is None
    )
    # 複数候補なら未特定にする。
    resolution = audit_service.resolve_audit_actor(
        [candidate, {**candidate, "user_id": 56}],
        action="invite_create",
        target_id=None,
        code="abc123",
        happened_at=now,
    )
    assert resolution.actor_id is None and resolution.note is not None


# --------------------------------------------------------------------------- #
# ボイス
# --------------------------------------------------------------------------- #
def _voice_state(channel, *, self_mute: bool = False, mute: bool = False, stream: bool = False):
    return SimpleNamespace(
        channel=channel,
        self_mute=self_mute,
        self_deaf=False,
        mute=mute,
        deaf=False,
        self_stream=stream,
        self_video=False,
    )


async def test_voice_events_cover_join_state_move_leave_and_filters(bot, db, monkeypatch):
    cog, events = await _capture(bot, db, monkeypatch, ["voice"])
    guild = _guild()
    member = SimpleNamespace(id=30, bot=False, guild=guild, __str__=lambda _self: "メンバー")
    vc1 = SimpleNamespace(id=100, name="一般VC")
    vc2 = SimpleNamespace(id=101, name="雑談VC")

    await cog.on_voice_state_update(member, _voice_state(None), _voice_state(vc1))
    assert [event.event_type for event in events] == ["voice_join"]
    assert events[0].channel_id == 100 and events[0].actor_id == 30

    await cog.on_voice_state_update(member, _voice_state(vc1), _voice_state(vc1, self_mute=True, stream=True))
    assert events[-1].event_type == "voice_state"
    changes = "\n".join(events[-1].detail["changes"])
    assert "マイクミュート: OFF → ON" in changes
    assert "画面共有: OFF → ON" in changes

    # 移動は本人かモデレーターかを区別できないため、実行者は推測せず未特定にする
    await cog.on_voice_state_update(member, _voice_state(vc1), _voice_state(vc2))
    assert events[-1].event_type == "voice_move"
    assert "移動: 一般VC → 雑談VC" in events[-1].detail["changes"][0]
    assert events[-1].actor_id is None and "区別できない" in events[-1].detail["actor_note"]

    # 変化が無ければ記録しない
    count = len(events)
    await cog.on_voice_state_update(member, _voice_state(vc1), _voice_state(vc1))
    assert len(events) == count

    # 両方とも除外されているチャンネルは記録しない（片方でも監視対象なら記録する）
    await audit_service.save_config(db, GUILD, updated_by=7, excluded_channel_ids=[100, 101])
    await cog.on_voice_state_update(member, _voice_state(None), _voice_state(vc1))
    await cog.on_voice_state_update(member, _voice_state(vc1), _voice_state(vc2))
    assert len(events) == count

    await audit_service.save_config(db, GUILD, updated_by=7, excluded_channel_ids=[101])
    await cog.on_voice_state_update(member, _voice_state(vc1), _voice_state(None))
    assert events[-1].event_type == "voice_leave" and events[-1].channel_id == 100
    # 退出は強制切断と区別できないため実行者を推測しない
    assert events[-1].actor_id is None and "強制切断" in events[-1].detail["actor_note"]

    # Bot は記録しない
    count = len(events)
    bot_member = SimpleNamespace(id=31, bot=True, guild=guild, __str__=lambda _self: "Bot")
    await cog.on_voice_state_update(bot_member, _voice_state(None), _voice_state(vc1))
    assert len(events) == count

    # 種別が OFF なら記録しない
    await audit_service.save_config(db, GUILD, updated_by=7, event_categories=[])
    await cog.on_voice_state_update(member, _voice_state(None), _voice_state(vc1))
    assert len(events) == count


async def test_voice_server_mute_uses_audit_log_or_reports_ambiguity(bot, db, monkeypatch):
    cog, events = await _capture(bot, db, monkeypatch, ["voice"])
    guild = _guild()
    member = SimpleNamespace(id=30, bot=False, guild=guild, __str__=lambda _self: "メンバー")
    vc = SimpleNamespace(id=100, name="一般VC")

    async def moderator(*_args, **_kwargs):
        return audit_service.ActorResolution(actor_id=77, actor_name="モデレーター")

    monkeypatch.setattr(cog, "_resolve_actor", moderator)
    await cog.on_voice_state_update(member, _voice_state(vc), _voice_state(vc, mute=True))
    assert events[-1].event_type == "voice_state"
    assert events[-1].actor_id == 77 and events[-1].actor_name == "モデレーター"

    async def ambiguous(*_args, **_kwargs):
        return audit_service.ActorResolution(
            note="監査ログの一致候補が複数（2 件）あったため、実行者を特定できませんでした。"
        )

    monkeypatch.setattr(cog, "_resolve_actor", ambiguous)
    await cog.on_voice_state_update(member, _voice_state(vc), _voice_state(vc, mute=True))
    assert events[-1].actor_id is None
    assert "複数" in events[-1].detail["actor_note"]

    # 一致する監査ログが無いサーバーミュートは未特定（note にも理由を残す）
    async def no_actor(*_args, **_kwargs):
        return audit_service.ActorResolution()

    monkeypatch.setattr(cog, "_resolve_actor", no_actor)
    await cog.on_voice_state_update(member, _voice_state(vc), _voice_state(vc, mute=True))
    assert events[-1].actor_id is None
    assert "一致しなかった" in events[-1].detail["actor_note"]


# --------------------------------------------------------------------------- #
# スレッド・フォーラム
# --------------------------------------------------------------------------- #
def _thread(**kwargs) -> SimpleNamespace:
    base = {
        "id": 300,
        "name": "質問",
        "guild": _guild(),
        "parent_id": 200,
        "parent": SimpleNamespace(type=discord.ChannelType.forum),
        "archived": False,
        "locked": False,
        "slowmode_delay": 0,
        "auto_archive_duration": 1440,
        "pinned": False,
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


async def test_thread_events_detect_forum_kind_and_respect_excluded_parent(bot, db, monkeypatch):
    cog, events = await _capture(bot, db, monkeypatch, ["thread"])
    guild = _guild()
    thread = _thread(guild=guild)

    async def creator(*_args, **_kwargs):
        return audit_service.ActorResolution(actor_id=5, actor_name="質問者")

    monkeypatch.setattr(cog, "_resolve_actor", creator)
    await cog.on_thread_create(thread)
    assert events[-1].event_type == "thread_create"
    assert events[-1].detail["kind"] == "フォーラム投稿"
    assert events[-1].actor_id == 5 and events[-1].channel_id == 200

    # 変化が無ければ記録しない
    count = len(events)
    await cog.on_thread_update(thread, _thread(guild=guild))
    assert len(events) == count

    before = _thread(guild=guild, name="質問")
    after = _thread(guild=guild, name="質問（解決）", archived=True, locked=True)
    await cog.on_thread_update(before, after)
    assert events[-1].event_type == "thread_update"
    changes = "\n".join(events[-1].detail["changes"])
    assert "名前: 質問 → 質問（解決）" in changes
    assert "アーカイブ: OFF → ON" in changes and "ロック: OFF → ON" in changes

    # 親チャンネルが除外なら記録しない
    await audit_service.save_config(db, GUILD, updated_by=7, excluded_channel_ids=[200])
    count = len(events)
    await cog.on_thread_create(thread)
    await cog.on_thread_delete(thread)
    await cog.on_thread_update(before, after)
    assert len(events) == count

    await audit_service.save_config(db, GUILD, updated_by=7, excluded_channel_ids=[])
    await cog.on_thread_delete(thread)
    assert events[-1].event_type == "thread_delete"


async def test_raw_thread_events_cover_uncached_threads_without_duplicates(bot, db, monkeypatch):
    cog, events = await _capture(bot, db, monkeypatch, ["thread"])
    guild = _guild()
    forum = SimpleNamespace(id=200, type=discord.ChannelType.forum)
    guild.get_channel = lambda channel_id: forum if channel_id == 200 else None
    monkeypatch.setattr(bot, "get_guild", lambda guild_id: guild if guild_id == GUILD else None)

    async def actor(*_args, **_kwargs):
        return audit_service.ActorResolution(actor_id=5, actor_name="管理者")

    monkeypatch.setattr(cog, "_resolve_actor", actor)
    # キャッシュにあるスレッドは raw では記録しない（on_thread_update / on_thread_delete が記録する）
    cached = SimpleNamespace(thread=SimpleNamespace(id=300))
    await cog.on_raw_thread_update(cached)
    await cog.on_raw_thread_delete(cached)
    assert events == []

    update_payload = SimpleNamespace(
        guild_id=GUILD,
        thread_id=301,
        parent_id=200,
        thread=None,
        data={"name": "アーカイブ後の名前変更", "thread_metadata": {"archived": True, "locked": True}},
    )
    await cog.on_raw_thread_update(update_payload)
    assert events[-1].event_type == "thread_update"
    assert events[-1].target_id == 301 and events[-1].target_name == "アーカイブ後の名前変更"
    assert events[-1].channel_id == 200 and events[-1].actor_id == 5
    text = "\n".join(events[-1].detail["changes"])
    assert "名前: アーカイブ後の名前変更" in text and "アーカイブ: ON" in text and "ロック: ON" in text
    assert "キャッシュに無い" in events[-1].detail["notice"]

    delete_payload = SimpleNamespace(guild_id=GUILD, thread_id=302, parent_id=200, thread=None)
    await cog.on_raw_thread_delete(delete_payload)
    assert events[-1].event_type == "thread_delete"
    assert events[-1].target_id == 302 and events[-1].detail["kind"] == "フォーラム投稿"

    # 親が除外・別ギルドなら記録しない
    await audit_service.save_config(db, GUILD, updated_by=7, excluded_channel_ids=[200])
    count = len(events)
    await cog.on_raw_thread_update(update_payload)
    await cog.on_raw_thread_delete(delete_payload)
    assert len(events) == count
    await audit_service.save_config(db, GUILD, updated_by=7, excluded_channel_ids=[])
    monkeypatch.setattr(bot, "get_guild", lambda _guild_id: None)
    await cog.on_raw_thread_update(update_payload)
    assert len(events) == count


# --------------------------------------------------------------------------- #
# 絵文字・スタンプ
# --------------------------------------------------------------------------- #
async def test_emoji_and_sticker_events_record_create_update_delete(bot, db, monkeypatch):
    cog, events = await _capture(bot, db, monkeypatch, ["emoji"])
    guild = _guild()
    emoji_a = SimpleNamespace(id=1, name="a", roles=[])
    emoji_b = SimpleNamespace(id=2, name="b", roles=[])

    await cog.on_guild_emojis_update(guild, [emoji_a], [emoji_a, emoji_b])
    assert [event.event_type for event in events] == ["emoji_create"]
    assert events[0].target_id == 2 and events[0].target_name == "b"

    renamed = SimpleNamespace(id=1, name="renamed", roles=[SimpleNamespace(name="モデレーター")])
    await cog.on_guild_emojis_update(guild, [emoji_a], [renamed])
    assert events[-1].event_type == "emoji_update"
    changes = "\n".join(events[-1].detail["changes"])
    assert "名前: a → renamed" in changes and "使用できるロール: 全員 → モデレーター" in changes

    # 変化なしは記録しない
    count = len(events)
    await cog.on_guild_emojis_update(guild, [renamed], [renamed])
    assert len(events) == count

    await cog.on_guild_emojis_update(guild, [renamed], [])
    assert events[-1].event_type == "emoji_delete" and events[-1].target_id == 1

    # 同じ名前でも別ロールに入れ替わったら ID で変更を検知する
    same_a = SimpleNamespace(id=1, name="絵文字", roles=[SimpleNamespace(id=10, name="モデレーター")])
    same_b = SimpleNamespace(id=1, name="絵文字", roles=[SimpleNamespace(id=11, name="モデレーター")])
    await cog.on_guild_emojis_update(guild, [same_a], [same_b])
    assert events[-1].event_type == "emoji_update"
    text = "\n".join(events[-1].detail["changes"])
    assert "(`10`)" in text and "(`11`)" in text

    sticker_a = SimpleNamespace(id=11, name="s", emoji="😀", description="old")
    sticker_b = SimpleNamespace(id=12, name="t", emoji="😎", description=None)
    await cog.on_guild_stickers_update(guild, [], [sticker_a, sticker_b])
    assert [event.event_type for event in events if event.event_type.startswith("sticker_")] == [
        "sticker_create",
        "sticker_create",
    ]
    updated = SimpleNamespace(id=11, name="s2", emoji="😀", description="new")
    await cog.on_guild_stickers_update(guild, [sticker_a], [updated])
    assert events[-1].event_type == "sticker_update"
    changes = "\n".join(events[-1].detail["changes"])
    assert "名前: s → s2" in changes and "説明を変更" in changes
    await cog.on_guild_stickers_update(guild, [updated], [])
    assert events[-1].event_type == "sticker_delete"

    # 種別が OFF なら記録しない
    await audit_service.save_config(db, GUILD, updated_by=7, event_categories=[])
    count = len(events)
    await cog.on_guild_emojis_update(guild, [], [emoji_a])
    await cog.on_guild_stickers_update(guild, [], [sticker_a])
    assert len(events) == count


# --------------------------------------------------------------------------- #
# 招待
# --------------------------------------------------------------------------- #
async def test_invite_events_match_by_code_and_respect_excluded_channel(bot, db, monkeypatch):
    cog, events = await _capture(bot, db, monkeypatch, ["invite"])
    guild = _guild()
    calls: list[tuple[str, int | None, str | None]] = []

    async def invite_actor(_guild, action, target_id, *, code=None, **_kwargs):
        calls.append((action.name, target_id, code))
        return audit_service.ActorResolution(actor_id=9, actor_name="招待者")

    monkeypatch.setattr(cog, "_resolve_actor", invite_actor)
    invite = SimpleNamespace(code="abc123", guild=guild, channel=SimpleNamespace(id=500))

    await cog.on_invite_create(invite)
    assert events[-1].event_type == "invite_create"
    assert events[-1].detail["code"] == "abc123" and events[-1].channel_id == 500
    assert events[-1].actor_id == 9
    assert calls == [("invite_create", None, "abc123")]

    await cog.on_invite_delete(invite)
    assert events[-1].event_type == "invite_delete"
    assert calls[-1] == ("invite_delete", None, "abc123")

    # 除外チャンネルの招待は記録しない
    await audit_service.save_config(db, GUILD, updated_by=7, excluded_channel_ids=[500])
    count = len(events)
    await cog.on_invite_create(invite)
    assert len(events) == count

    # ギルドが分からない・コードが無い招待は記録しない
    await audit_service.save_config(db, GUILD, updated_by=7, excluded_channel_ids=[])
    await cog.on_invite_create(SimpleNamespace(code="abc", guild=None, channel=SimpleNamespace(id=500)))
    await cog.on_invite_create(SimpleNamespace(code=None, guild=guild, channel=SimpleNamespace(id=500)))
    assert len(events) == count


# --------------------------------------------------------------------------- #
# ニックネーム変更
# --------------------------------------------------------------------------- #
def _member(**kwargs) -> SimpleNamespace:
    base = {
        "id": 30,
        "bot": False,
        "guild": _guild(),
        "timed_out_until": None,
        "roles": [],
        "nick": None,
        "__str__": lambda _self: "メンバー",
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


async def test_nickname_change_is_recorded_only_when_category_is_enabled(bot, db, monkeypatch):
    cog, events = await _capture(bot, db, monkeypatch, ["nickname"])

    async def actor(*_args, **_kwargs):
        return audit_service.ActorResolution(actor_id=77, actor_name="モデレーター")

    monkeypatch.setattr(cog, "_resolve_actor", actor)
    await cog.on_member_update(_member(nick=None), _member(nick="新しい名前"))
    assert [event.event_type for event in events] == ["member_nickname"]
    assert events[0].actor_id == 77 and events[0].target_id == 30
    assert "ニックネーム: （なし） → 新しい名前" in events[0].detail["changes"][0]

    await cog.on_member_update(_member(nick="新しい名前"), _member(nick=None))
    assert events[-1].event_type == "member_nickname"
    assert "新しい名前 → （なし）" in events[-1].detail["changes"][0]

    # 変化なしは記録しない
    count = len(events)
    await cog.on_member_update(_member(nick="同じ"), _member(nick="同じ"))
    assert len(events) == count

    # 種別が OFF なら記録しない
    await audit_service.save_config(db, GUILD, updated_by=7, event_categories=[])
    await cog.on_member_update(_member(nick=None), _member(nick="新しい名前"))
    assert len(events) == count

    # Bot は記録しない
    await audit_service.save_config(db, GUILD, updated_by=7, event_categories=["nickname"])
    await cog.on_member_update(_member(nick=None, bot=True), _member(nick="新しい名前", bot=True))
    assert len(events) == count


# --------------------------------------------------------------------------- #
# 予定イベント
# --------------------------------------------------------------------------- #
def _scheduled_event(**kwargs) -> SimpleNamespace:
    start = datetime.now(UTC) + timedelta(hours=1)
    base = {
        "id": 600,
        "name": "ゲーム会",
        "guild": _guild(),
        "start_time": start,
        "end_time": start + timedelta(hours=2),
        "status": SimpleNamespace(name="scheduled"),
        "location": "一般VC",
        "description": "説明",
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


async def test_scheduled_event_events_record_fields_and_changes(bot, db, monkeypatch):
    cog, events = await _capture(bot, db, monkeypatch, ["scheduled_event"])
    event = _scheduled_event()

    async def creator(*_args, **_kwargs):
        return audit_service.ActorResolution(actor_id=5, actor_name="作成者")

    monkeypatch.setattr(cog, "_resolve_actor", creator)
    await cog.on_scheduled_event_create(event)
    assert events[-1].event_type == "scheduled_event_create"
    assert events[-1].target_id == 600 and events[-1].target_name == "ゲーム会"
    assert "starts_at" in events[-1].detail and events[-1].detail["status"] == "scheduled"
    assert events[-1].detail["location"] == "一般VC"

    # 変化が無ければ記録しない
    count = len(events)
    await cog.on_scheduled_event_update(event, _scheduled_event())
    assert len(events) == count

    after = _scheduled_event(
        name="ゲーム会（変更）",
        status=SimpleNamespace(name="active"),
        location="雑談VC",
        description="新しい説明",
    )
    await cog.on_scheduled_event_update(event, after)
    assert events[-1].event_type == "scheduled_event_update"
    changes = "\n".join(events[-1].detail["changes"])
    assert "名前: ゲーム会 → ゲーム会（変更）" in changes
    assert "状態: scheduled → active" in changes
    assert "場所: 一般VC → 雑談VC" in changes and "説明を変更" in changes

    await cog.on_scheduled_event_delete(after)
    assert events[-1].event_type == "scheduled_event_delete"

    # 種別が OFF なら記録しない
    await audit_service.save_config(db, GUILD, updated_by=7, event_categories=[])
    count = len(events)
    await cog.on_scheduled_event_create(event)
    assert len(events) == count


# --------------------------------------------------------------------------- #
# 設定コマンド
# --------------------------------------------------------------------------- #
def _ctx(guild) -> SimpleNamespace:
    sent: list[discord.Embed] = []

    async def send(*_args, embed=None, **_kwargs) -> None:
        sent.append(embed)

    async def defer(*_args, **_kwargs) -> None:
        return None

    return SimpleNamespace(
        guild=guild,
        author=SimpleNamespace(id=7, __str__=lambda _self: "管理者"),
        interaction=None,
        send=send,
        defer=defer,
        sent=sent,
    )


async def test_logging_category_command_toggles_and_reports_changes(bot, db, monkeypatch):
    cog, events = await _capture(bot, db, monkeypatch, [])
    guild = _guild()

    ctx = _ctx(guild)
    await cog.category_command(ctx, "voice", "on")
    config = await audit_service.get_config(db, GUILD)
    assert config.event_categories == ["voice"]
    text = "\n".join(f"{field.name}: {field.value}" for embed in ctx.sent for field in embed.fields)
    assert "OFF → ON" in text

    # 省略すると現在の逆へ
    ctx = _ctx(guild)
    await cog.category_command(ctx, "voice", None)
    assert (await audit_service.get_config(db, GUILD)).event_categories == []

    # 同じ値なら変更しない
    ctx = _ctx(guild)
    await cog.category_command(ctx, "voice", "off")
    assert (await audit_service.get_config(db, GUILD)).event_categories == []

    # 不正な種別はエラーで止める
    ctx = _ctx(guild)
    await cog.category_command(ctx, "unknown", "on")
    assert "不正" in (ctx.sent[-1].title or "")

    # categories は現在の ON/OFF を表示する
    await audit_service.save_config(db, GUILD, updated_by=7, event_categories=["invite"])
    ctx = _ctx(guild)
    await cog.categories_command(ctx)
    text = "\n".join(f"{field.name}: {field.value}" for field in ctx.sent[-1].fields)
    assert "招待" in text and "ON" in text

    # 設定変更は詳細監査ログの settings_update として残る（本体が ON のとき）
    await audit_service.save_config(db, GUILD, updated_by=7, enabled=False)
    await _enable(db, [])
    await cog.category_command(_ctx(guild), "thread", "on")
    assert any(event.event_type == "settings_update" for event in events)


async def test_exclude_command_accepts_voice_channels_and_rejects_categories(bot, db):
    await _enable(db, [])
    cog = bot.get_cog("AuditLogging")
    guild = _guild()
    guild.get_channel = lambda _channel_id: None
    guild.owner_id = None  # 警告 DM を送らずに終わらせる
    ctx = _ctx(guild)

    voice = SimpleNamespace(id=560, mention="<#560>")
    await cog.exclude_command(ctx, voice)
    assert (await audit_service.get_config(db, GUILD)).excluded_channel_ids == [560]
    await cog.include_command(_ctx(guild), voice)
    assert (await audit_service.get_config(db, GUILD)).excluded_channel_ids == []

    category_channel = MagicMock(spec=discord.CategoryChannel)
    category_channel.id = 561
    ctx = _ctx(guild)
    await cog.exclude_command(ctx, category_channel)
    assert "カテゴリ" in (ctx.sent[-1].description or "")
    await cog.include_command(ctx, category_channel)
    assert "カテゴリ" in (ctx.sent[-1].description or "")


async def test_event_category_map_and_stale_config_guard(db):
    assert audit_service.event_category("voice_join") == "voice"
    assert audit_service.event_category("sticker_update") == "emoji"
    assert audit_service.event_category("member_nickname") == "nickname"
    assert audit_service.event_category("message_delete") is None

    await _enable(db, ["voice"])
    stale = await audit_service.get_config(db, GUILD)
    await audit_service.save_config(db, GUILD, updated_by=7, event_categories=[])
    # 受付時の設定では voice が ON でも、書き込みトランザクション内の最新設定が OFF なら保存しない。
    event_id = await audit_service.record_event(
        db, stale, audit_service.LogEvent(event_type="voice_join", actor_id=1, target_id=1)
    )
    assert event_id is None
    assert await audit_service.count_events(db, GUILD) == 0

    # expect_event_categories が最新値と違えば保存を拒否する（古い Web フォーム対策）。
    with pytest.raises(ValueError, match="読み込み直して"):
        await audit_service.save_config(
            db, GUILD, updated_by=7, event_categories=["invite"], expect_event_categories=["voice"]
        )
    assert (await audit_service.get_config(db, GUILD)).event_categories == []
    saved, _ = await audit_service.save_config(
        db, GUILD, updated_by=7, event_categories=["voice"], expect_event_categories=[]
    )
    assert saved.event_categories == ["voice"]


async def test_emit_does_not_deliver_after_category_is_turned_off(bot, db, monkeypatch):
    await _enable(db, ["voice"])
    stale = await audit_service.get_config(db, GUILD)
    await audit_service.save_config(db, GUILD, updated_by=7, event_categories=[])
    cog = bot.get_cog("AuditLogging")
    guild = _guild()

    def fail_get_channel(_channel_id):
        raise AssertionError("種別が OFF なのに送信先を取得しました")

    guild.get_channel = fail_get_channel
    await cog._emit(guild, stale, audit_service.LogEvent(event_type="voice_join", actor_id=1, target_id=1))
    assert await audit_service.count_events(db, GUILD) == 0
