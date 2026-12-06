from __future__ import annotations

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
