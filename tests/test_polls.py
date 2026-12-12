from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from services import polls


def test_parse_options_variants():
    options = polls.parse_options("ラーメン|カレー|寿司")
    assert [option.id for option in options] == ["a", "b", "c"]
    assert [option.label for option in options] == ["ラーメン", "カレー", "寿司"]
    assert len(polls.parse_options("A\nB")) == 2


@pytest.mark.parametrize("raw", ["", "ひとつだけ", "A|B|C|D|E|F", "A|A", "|"])
def test_parse_options_rejects(raw):
    with pytest.raises(ValueError):
        polls.parse_options(raw)


def test_parse_options_length_limit():
    with pytest.raises(ValueError):
        polls.parse_options("A|" + "い" * 200)


def test_clean_title():
    assert polls.clean_title("  昼ごはん  ") == "昼ごはん"
    with pytest.raises(ValueError):
        polls.clean_title(" ")
    with pytest.raises(ValueError):
        polls.clean_title("あ" * 300)


async def _create_poll(db, *, multiple: bool = False, anonymous: bool = False):
    return await polls.create(
        db,
        message_id=50,
        guild_id=1,
        channel_id=2,
        author_id=3,
        title="昼ごはん",
        options=polls.parse_options("ラーメン|カレー"),
        multiple=multiple,
        anonymous=anonymous,
    )


async def test_single_vote_replaces_and_toggles(db):
    await _create_poll(db)
    assert await polls.toggle_vote(db, 50, 7, "a") == "added"
    assert await polls.counts(db, 50) == {"a": 1}
    assert await polls.toggle_vote(db, 50, 7, "b") == "added"
    assert await polls.counts(db, 50) == {"b": 1}
    assert await polls.toggle_vote(db, 50, 7, "b") == "removed"
    assert await polls.counts(db, 50) == {}


async def test_multi_vote_keeps_both(db):
    await _create_poll(db, multiple=True)
    assert await polls.toggle_vote(db, 50, 7, "a") == "added"
    assert await polls.toggle_vote(db, 50, 7, "b") == "added"
    assert await polls.counts(db, 50) == {"a": 1, "b": 1}
    assert await polls.total_voters(db, 50) == 1
    voters = await polls.voters(db, 50)
    assert voters["a"] == [7]


async def test_vote_after_end_and_invalid_option(db):
    await _create_poll(db)
    assert await polls.toggle_vote(db, 50, 7, "z") == "invalid"
    assert await polls.toggle_vote(db, 999, 7, "a") == "invalid"
    assert await polls.end(db, 50) is not None
    assert await polls.end(db, 50) is None
    assert await polls.toggle_vote(db, 50, 7, "a") == "ended"


async def test_create_with_duration_sets_ends_at_and_due(db):
    now = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
    poll = await polls.create(
        db,
        message_id=60,
        guild_id=1,
        channel_id=2,
        author_id=3,
        title="部活の時間",
        options=polls.parse_options("17時|18時"),
        duration_seconds=1800,
        now=now,
    )
    assert poll.ends_at == (now + timedelta(minutes=30)).isoformat()
    assert poll.ends_datetime == now + timedelta(minutes=30)
    stored = await polls.get(db, 60)
    assert stored is not None
    assert stored.ends_at == poll.ends_at

    # 期限前は対象外、期限を過ぎると自動締切の対象になる。
    assert await polls.due(db, now=now + timedelta(minutes=29)) == []
    due = await polls.due(db, now=now + timedelta(minutes=31))
    assert [item.message_id for item in due] == [60]

    ended = await polls.end(db, 60)
    assert ended is not None
    assert await polls.due(db, now=now + timedelta(hours=2)) == []


async def test_poll_without_duration_has_no_deadline(db):
    poll = await _create_poll(db)
    assert poll.ends_at is None
    assert poll.ends_datetime is None
    assert await polls.due(db, now=datetime(2030, 1, 1, tzinfo=UTC)) == []


def test_deadline_after_validates_and_formats():
    now = datetime(2026, 12, 7, 0, 0, tzinfo=UTC)
    assert polls.deadline_after(60, now=now) == (now + timedelta(seconds=60)).isoformat()
    with pytest.raises(ValueError):
        polls.deadline_after(0, now=now)


async def test_auto_close_updates_embed_and_disables_buttons(bot, monkeypatch):
    """期限が来た投票を tasks.loop から締め切り、Embed とボタンを更新する。"""
    from cogs.polls import PollView

    now = datetime.now(UTC)
    await polls.create(
        bot.db,
        message_id=70,
        guild_id=1,
        channel_id=2,
        author_id=3,
        title="自動締切",
        options=polls.parse_options("A|B"),
        duration_seconds=1,
        now=now - timedelta(seconds=5),
    )
    await polls.toggle_vote(bot.db, 70, 7, "a")

    class FakeMessage:
        id = 70

        def __init__(self) -> None:
            self.edited: dict | None = None

        async def edit(self, **kwargs) -> None:
            self.edited = kwargs

    class FakeChannel:
        def __init__(self, message: FakeMessage) -> None:
            self.message = message

        async def fetch_message(self, message_id: int) -> FakeMessage:
            return self.message

    message = FakeMessage()
    monkeypatch.setattr(bot, "get_channel", lambda channel_id: FakeChannel(message))
    cog = bot.get_cog("Polls")
    assert cog is not None
    await cog._close_due(70)

    stored = await polls.get(bot.db, 70)
    assert stored is not None and stored.ended is True
    assert message.edited is not None
    embed = message.edited["embed"]
    assert "締め切りました" in embed.description
    view = message.edited["view"]
    assert isinstance(view, PollView)
    # 投票・取り消し・締切ボタンは無効化し、自分の投票確認だけは使えるままにする。
    locked = {"poll:vote:a", "poll:vote:b", "poll:reset", "poll:end"}
    assert all(child.disabled for child in view.children if child.custom_id in locked)
    assert any(child.custom_id == "poll:mine" and not child.disabled for child in view.children)


async def test_result_lines(db):
    poll = await _create_poll(db)
    await polls.toggle_vote(db, 50, 7, "a")
    await polls.toggle_vote(db, 50, 8, "a")
    await polls.toggle_vote(db, 50, 9, "b")
    counts = await polls.counts(db, 50)
    lines = polls.result_lines(poll, counts, total=3)
    assert lines[0][0] == "ラーメン"
    assert lines[0][1] == 2
    assert round(lines[0][2]) == 67
    assert lines[1][1] == 1


async def test_votes_of_and_clear(db):
    await _create_poll(db, multiple=True)
    await polls.toggle_vote(db, 50, 7, "a")
    await polls.toggle_vote(db, 50, 7, "b")
    assert await polls.votes_of(db, 50, 7) == ["a", "b"]
    assert sorted(await polls.votes_of(db, 50, 8)) == []
    assert await polls.clear_votes(db, 50, 7) == 2
    assert await polls.counts(db, 50) == {}
    assert await polls.clear_votes(db, 50, 7) == 0


async def test_clear_votes_after_end(db):
    await _create_poll(db)
    await polls.toggle_vote(db, 50, 7, "a")
    await polls.end(db, 50)
    assert await polls.clear_votes(db, 50, 7) == 0
    assert await polls.votes_of(db, 50, 7) == ["a"]


async def test_create_rejects_invalid_options(db):
    # サービス境界でも選択肢を検証する（`parse_options` を経ない直接呼び出し）。
    base = {"message_id": 60, "guild_id": 1, "channel_id": 2, "author_id": 3, "title": "質問"}
    invalid = [
        [polls.PollOption(id="a", label="only")],
        [polls.PollOption(id=str(i), label=f"x{i}") for i in range(6)],
        [polls.PollOption(id="a", label="x"), polls.PollOption(id="a", label="y")],
        [polls.PollOption(id="a", label="x"), polls.PollOption(id="z", label="y")],
        [polls.PollOption(id="a", label="same"), polls.PollOption(id="b", label=" same ")],
        [polls.PollOption(id="a", label="x" * (polls.MAX_OPTION_LENGTH + 1)), polls.PollOption(id="b", label="y")],
        [polls.PollOption(id="a", label="  "), polls.PollOption(id="b", label="y")],
    ]
    for options in invalid:
        with pytest.raises(ValueError):
            await polls.create(db, options=options, **base)
    assert await polls.get(db, 60) is None
