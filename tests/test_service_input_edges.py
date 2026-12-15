"""入力検証の境界（welcome / guild_settings / verify / ai_moderation / tickets / analytics / backup）。

Web ダッシュボードと Cog の両方から同じサービスを呼ぶため、壊れた型・範囲外の値・
境界ちょうどの値で「保存しない」「例外にする」を固定する。仕様は変えない。
"""

from __future__ import annotations

import json as json_module
import math
from datetime import UTC, datetime, timedelta

import pytest

from services import ai_moderation, analytics, backup, guild_settings, tickets, verify, welcome

# --- welcome -------------------------------------------------------------


def test_parse_color_accepts_every_documented_form():
    assert welcome.parse_color(None) == welcome.DEFAULT_EMBED_COLOR
    assert welcome.parse_color("") == welcome.DEFAULT_EMBED_COLOR
    assert welcome.parse_color("   ") == welcome.DEFAULT_EMBED_COLOR
    assert welcome.parse_color("#57F287") == 0x57F287
    assert welcome.parse_color("57f287") == 0x57F287
    assert welcome.parse_color("0x57F287") == 0x57F287
    assert welcome.parse_color(0x57F287) == 0x57F287
    assert welcome.parse_color(0) == 0


@pytest.mark.parametrize("value", ["#57F28", "#57F2877", "#GGGGGG", "blue", "0x"])
def test_parse_color_rejects_bad_hex(value):
    with pytest.raises(ValueError):
        welcome.parse_color(value)


def test_parse_color_rejects_out_of_range_integers():
    with pytest.raises(ValueError):
        welcome.parse_color(-1)
    with pytest.raises(ValueError):
        welcome.parse_color(0x1000000)


def test_strict_bool_does_not_read_strings_as_truthy():
    assert welcome.strict_bool(True) is True
    assert welcome.strict_bool(False) is False
    assert welcome.strict_bool(1) is True
    assert welcome.strict_bool(0) is False
    for value in ("true", "false", 2, None, [1]):
        with pytest.raises(ValueError):
            welcome.strict_bool(value)


def test_strict_optional_id_rejects_negative_and_huge_values():
    assert welcome.strict_optional_id(None) is None
    assert welcome.strict_optional_id("") is None
    assert welcome.strict_optional_id("  ") is None
    assert welcome.strict_optional_id(42) == 42
    assert welcome.strict_optional_id("42") == 42
    assert welcome.strict_optional_id(2**63 - 1) == 2**63 - 1
    for value in (0, -1, 2**63, True, "abc", 1.5, [1]):
        with pytest.raises(ValueError):
            welcome.strict_optional_id(value)


def test_normalize_auto_roles_dedupes_and_validates():
    assert welcome.normalize_auto_roles([5, 5, "6"]) == [5, 6]
    assert welcome.normalize_auto_roles([]) == []
    with pytest.raises(ValueError):
        welcome.normalize_auto_roles("5")
    with pytest.raises(ValueError):
        welcome.normalize_auto_roles([True])
    with pytest.raises(ValueError):
        welcome.normalize_auto_roles([0])
    with pytest.raises(ValueError):
        welcome.normalize_auto_roles([welcome.tuning.MAX_SNOWFLAKE + 1])
    with pytest.raises(ValueError):  # 上限個数を超える
        welcome.normalize_auto_roles(list(range(1, welcome.MAX_AUTO_ROLES + 2)))


def test_welcome_message_and_title_validation():
    assert welcome.validate_message("  hi  ") == "hi"
    with pytest.raises(ValueError):
        welcome.validate_message("   ")
    with pytest.raises(ValueError):
        welcome.validate_message(123)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        welcome.validate_message("x" * (welcome.MAX_MESSAGE + 1))
    with pytest.raises(ValueError):
        welcome.clean_embed_title("   ")
    with pytest.raises(ValueError):
        welcome.clean_embed_title("x" * (welcome.MAX_TITLE + 1))


def test_render_replaces_each_placeholder_once():
    assert welcome.render(
        "{user} が {server} に参加（{count} 人目）", user="ゆうし", mention="@ゆうし", server="永山", count=3
    ) == ("ゆうし が 永山 に参加（3 人目）")
    # 置換後の値に含まれる `{server}` を再展開しない（ユーザー名で偽装できない）。
    assert welcome.render("{user} / {server}", user="{server}", mention="", server="S", count=1) == "{server} / S"
    # 未知のプレースホルダーはそのまま残す。
    assert welcome.render("{unknown} {user}", user="u", mention="", server="", count=0) == "{unknown} u"


async def test_welcome_update_rejects_unknown_and_unchanged_guards(db):
    with pytest.raises(ValueError):
        await welcome.update_settings(db, 1, unknown_field="x")
    await welcome.update_settings(db, 1, enabled=True)
    # 画面が読んだ有効・無効（False）と保存時（True）が違えば、上書きせずに断る。
    with pytest.raises(ValueError):
        await welcome.update_settings(db, 1, enabled=True, expect_enabled=False)
    # 期待値と一致すれば保存できる。
    saved = await welcome.update_settings(db, 1, enabled=True, expect_enabled=True)
    assert saved.enabled is True


async def test_welcome_update_rejects_duplicate_auto_role_values(db):
    await welcome.update_settings(db, 1, auto_role_ids=[10])
    with pytest.raises(ValueError):
        await welcome.update_settings(db, 1, auto_role_ids=[10], expect_auto_role_ids=[11])


# --- guild_settings ------------------------------------------------------


def test_guild_settings_id_coercion():
    assert guild_settings._coerce_id(None, field_name="ID") is None  # noqa: SLF001
    assert guild_settings._coerce_id("  ", field_name="ID") is None  # noqa: SLF001
    assert guild_settings._coerce_id("42", field_name="ID") == 42  # noqa: SLF001
    assert guild_settings._coerce_id(42, field_name="ID") == 42  # noqa: SLF001
    for value in (True, "abc", "1.0", [1], 1.5):
        with pytest.raises(ValueError):
            guild_settings._coerce_id(value, field_name="ID")  # noqa: SLF001
    # 4300 桁を超える数字は ValueError（英語の内部メッセージを漏らさない）。
    with pytest.raises(ValueError):
        guild_settings._coerce_id("9" * 4400, field_name="ID")  # noqa: SLF001


def test_guild_settings_id_list_rejects_strings_and_limits_size():
    assert guild_settings._coerce_id_list(None, field_name="ID") == []  # noqa: SLF001
    assert guild_settings._coerce_id_list([1, "2", 1], field_name="ID") == [1, 2]  # noqa: SLF001
    for value in ("123", b"123", 123, {"a": 1}):
        with pytest.raises(ValueError):
            guild_settings._coerce_id_list(value, field_name="ID")  # noqa: SLF001
    with pytest.raises(ValueError):
        guild_settings._coerce_id_list(list(range(1, 52)), field_name="ID")  # noqa: SLF001


def test_guild_settings_ai_thresholds_and_ranges():
    assert guild_settings.check_ai_threshold(1) == 1
    assert guild_settings.check_ai_threshold("99") == 99
    for value in (True, 0, 100, "abc", None, 1.5):
        with pytest.raises(ValueError):
            guild_settings.check_ai_threshold(value)

    assert guild_settings.check_ai_heat(0) == 0.0
    assert guild_settings.check_ai_heat("1.5") == 1.5
    for value in (True, -1, math.inf, math.nan, "abc"):
        with pytest.raises(ValueError):
            guild_settings.check_ai_heat(value)

    assert guild_settings.check_ai_confidence(0.0) == 0.0
    assert guild_settings.check_ai_confidence(1) == 1.0
    for value in (True, -0.1, 1.1, math.nan, "abc"):
        with pytest.raises(ValueError):
            guild_settings.check_ai_confidence(value)

    guild_settings.validate_ai_thresholds(10, 90)
    with pytest.raises(ValueError):
        guild_settings.validate_ai_thresholds(90, 10)
    with pytest.raises(ValueError):
        guild_settings.validate_ai_thresholds(10, 10)


def test_guild_settings_stored_values_fall_back_instead_of_crashing():
    assert guild_settings.safe_threshold("broken", default=70) == 70
    assert guild_settings.safe_threshold(0, default=70) == 70
    assert guild_settings.safe_threshold(99, default=70) == 99
    assert guild_settings.safe_heat("-1", default=1.0) == 1.0
    assert guild_settings.safe_heat("nan", default=1.0) == 1.0
    assert guild_settings.safe_confidence("2", default=0.5) == 0.5
    assert guild_settings.safe_confidence(0.25, default=0.5) == 0.25
    assert guild_settings._safe_int_list("壊れた") == []  # noqa: SLF001
    assert guild_settings._safe_int_list('["1", 1, "x"]') == [1]  # noqa: SLF001


def test_guild_settings_safe_getters_survive_broken_stored_values():
    assert guild_settings._loads("", {}) == {}  # noqa: SLF001
    assert guild_settings._loads("{broken", []) == []  # noqa: SLF001
    assert guild_settings._safe_int_list("壊れた") == []  # noqa: SLF001
    assert guild_settings._safe_int_list('"文字列"') == []  # noqa: SLF001
    assert guild_settings.safe_heat(None, default=2.0) == 2.0
    assert guild_settings.safe_heat("abc", default=2.0) == 2.0
    assert guild_settings.safe_confidence(None, default=0.5) == 0.5
    assert guild_settings.safe_confidence("abc", default=0.5) == 0.5


@pytest.mark.parametrize(
    "overrides",
    [
        "not-a-dict",
        ["decay_per_minute"],
        {"unknown_key": 1},
        {"decay_per_minute": [1]},
        {"decay_per_minute": "abc"},
        {"decay_per_minute": -1},
        {"decay_per_minute": float("inf")},
        {"weights": ["spam"]},
        {"weights": {"unknown_rule": 1}},
        {"weights": {"spam": True}},
        {"weights": {"spam": "abc"}},
        {"weights": {"spam": -1}},
        {"thresholds": ["a"]},
        {"x": "y" * 5000},
    ],
)
def test_guild_settings_rejects_bad_overrides(overrides):
    with pytest.raises(ValueError):
        guild_settings.validate_overrides(overrides)


def test_guild_settings_accepts_documented_overrides():
    assert guild_settings.validate_overrides({"decay_per_minute": 1}) == {"decay_per_minute": 1}
    assert guild_settings.validate_overrides({}) == {}


def test_guild_settings_merge_overrides_removes_and_adds_entries():
    current = {"decay_per_minute": 1, "weights": {"spam": 2, "invite": 3}, "thresholds": {"gray": 30}}
    merged = guild_settings.merge_overrides(
        current, {"decay_per_minute": None, "weights": {"spam": None, "link": 1}, "thresholds": None}
    )
    assert "decay_per_minute" not in merged
    assert merged["weights"] == {"invite": 3, "link": 1}
    assert "thresholds" not in merged
    # 元の辞書は書き換えない。
    assert current["weights"] == {"spam": 2, "invite": 3}


async def test_guild_settings_update_id_list_add_remove_and_limits(db):
    settings, changed = await guild_settings.update_id_list(db, 1, field="allowed_bot_ids", target_id=123, add=True)
    assert changed is True and settings.allowed_bot_ids == [123]
    # 2 回目は「変更なし」。
    settings, changed = await guild_settings.update_id_list(db, 1, field="allowed_bot_ids", target_id=123, add=True)
    assert changed is False and settings.allowed_bot_ids == [123]
    settings, changed = await guild_settings.update_id_list(db, 1, field="allowed_bot_ids", target_id=123, add=False)
    assert changed is True and settings.allowed_bot_ids == []
    # 存在しない ID の削除は「変更なし」。
    assert (await guild_settings.update_id_list(db, 1, field="allowed_bot_ids", target_id=999, add=False))[1] is False


async def test_guild_settings_update_id_list_rejects_unknown_fields(db):
    with pytest.raises(ValueError):
        await guild_settings.update_id_list(db, 1, field="admin_role_ids", target_id=1, add=True)
    with pytest.raises(ValueError):
        await guild_settings.update_id_list(db, 1, field="allowed_bot_ids", target_id=True, add=True)


async def test_guild_settings_update_id_list_rolls_back_when_the_list_is_full(db):
    async with db.transaction() as conn:
        await conn.execute(
            "INSERT INTO guild_settings (guild_id, allowed_bot_ids, updated_at) VALUES (1, ?, '2026-01-01T00:00:00+00:00')",
            (json_module.dumps(list(range(1, guild_settings.ID_LIST_MAX + 1))),),
        )
    with pytest.raises(ValueError):
        await guild_settings.update_id_list(db, 1, field="allowed_bot_ids", target_id=999, add=True)
    settings = await guild_settings.get_settings(db, 1)
    assert len(settings.allowed_bot_ids) == guild_settings.ID_LIST_MAX


# --- verify --------------------------------------------------------------


def test_verify_role_ids_reject_values_int_would_silently_truncate():
    assert verify.clean_role_id(10, field_name="認証済み") == 10
    assert verify.clean_role_id("10", field_name="認証済み") == 10
    assert verify.clean_role_id("0010", field_name="認証済み") == 10
    # 前後の空白は許す（`int(" 10 ")` と同じ結果になるため）。
    assert verify.clean_role_id(" 10 ", field_name="認証済み") == 10
    for value in (10.5, "10.5", "1_0", True, 0, -1, None, "abc"):
        with pytest.raises(ValueError):
            verify.clean_role_id(value, field_name="認証済み")


def test_verify_validate_roles_rejects_the_same_role_twice():
    assert verify.validate_roles(10, None) == (10, None)
    assert verify.validate_roles(10, 11) == (10, 11)
    with pytest.raises(ValueError):
        verify.validate_roles(10, 10)


def test_verify_mode_and_text_validation():
    assert verify.validate_mode("button") == "button"
    assert verify.validate_mode("math") == "math"
    # 大文字・前後の空白は許す（画面からの入力をそのまま受けられるように）。
    assert verify.validate_mode(" MATH ") == "math"
    for value in (None, "", "captcha", "classic"):
        with pytest.raises(ValueError):
            verify.validate_mode(value)
    with pytest.raises(ValueError):
        verify.clean_title("x" * (verify.MAX_TITLE + 1))
    with pytest.raises(ValueError):
        verify.clean_description("x" * (verify.MAX_DESCRIPTION + 1))
    assert verify.default_description("math") == verify.DEFAULT_DESCRIPTION_MATH
    assert verify.default_description("button") == verify.DEFAULT_DESCRIPTION_BUTTON


def test_verify_panel_payload_uses_defaults_when_unset():
    payload = verify.panel_payload(verify.VerifySettings(guild_id=1))
    assert payload["title"] == verify.DEFAULT_TITLE
    assert payload["description"] == verify.DEFAULT_DESCRIPTION_BUTTON
    assert payload["guild_id"] == 1


def test_verify_challenge_expiry_boundaries():
    # 未来日時でもタイムゾーンが無ければ「判定不能」＝期限切れ扱い（UTC と読み替えない）。
    naive = verify.Challenge(guild_id=1, user_id=2, question="1 + 1 = ?", answer="2", expires_at="2999-01-01T00:00:00")
    assert verify.is_expired(naive) is True
    assert verify.seconds_left(naive) == 0
    broken = verify.Challenge(guild_id=1, user_id=2, question="q", answer="a", expires_at="壊れた")
    assert verify.is_expired(broken) is True
    assert verify.seconds_left(broken) == 0
    future = verify.Challenge(guild_id=1, user_id=2, question="q", answer="a", expires_at="2026-12-15T12:00:10+00:00")
    now = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    assert verify.is_expired(future, now=now) is False
    assert verify.seconds_left(future, now=now) == 10
    assert verify.is_expired(future, now=now + timedelta(seconds=10)) is True


def test_verify_normalize_answer_absorbs_full_width_and_spaces():
    assert verify.normalize_answer("　１２　") == "12"
    assert verify.normalize_answer(None) == ""
    assert verify.normalize_answer(12) == "12"


def test_verify_make_problem_stays_within_the_documented_range():
    import random as random_module

    rng = random_module.Random(7)
    for _ in range(200):
        question, answer = verify.make_problem(rng)
        assert " = ?" in question
        assert len(answer) <= verify.MAX_ANSWER_LENGTH
        assert int(answer) >= 0


# --- ai_moderation -------------------------------------------------------


def _answers_payload(**overrides):
    payload = {
        "answers": {
            "category": {"type": "choice", "choice": "spam_scam", "confidence": 0.9},
            "severity": {"type": "score", "score": 3, "confidence": 0.8},
        },
        "model": "test-model",
    }
    payload["answers"].update(overrides)
    return payload


def test_ai_parse_answer_normalizes_the_severity_score():
    judgment = ai_moderation.parse_answer(_answers_payload(), model="fallback")
    assert judgment.category == "spam_scam"
    assert judgment.score == 33  # 3 / 9 * 100
    assert judgment.model == "test-model"
    assert 0.0 <= judgment.confidence <= 1.0


@pytest.mark.parametrize(
    "payload",
    [
        None,
        "text",
        {},
        {"answers": []},
        {"answers": {"category": {}, "severity": {}}},
        _answers_payload(category={"type": "score", "choice": "spam_scam", "confidence": 0.9}),
        _answers_payload(category={"type": "choice", "choice": "unknown", "confidence": 0.9}),
        _answers_payload(category={"type": "choice", "choice": "spam_scam", "confidence": True}),
        _answers_payload(category={"type": "choice", "choice": "spam_scam", "confidence": 1.5}),
        _answers_payload(
            category={"type": "choice", "choice": "spam_scam", "confidence": 0.9, "probabilities": {"x": 0.1}}
        ),
        _answers_payload(category={"type": "choice", "choice": "spam_scam", "confidence": 0.9, "probabilities": []}),
        _answers_payload(severity={"type": "score", "score": 10, "confidence": 0.9}),
        _answers_payload(severity={"type": "score", "score": -1, "confidence": 0.9}),
        _answers_payload(severity={"type": "score", "score": 3, "confidence": 2}),
        _answers_payload(severity={"type": "score", "score": float("nan"), "confidence": 0.9}),
    ],
)
def test_ai_parse_answer_rejects_out_of_spec_answers(payload):
    with pytest.raises(ai_moderation.JevInvalidResponse):
        ai_moderation.parse_answer(payload, model="fallback")


def test_ai_parse_answer_keeps_only_a_sane_token_count():
    payload = _answers_payload()
    payload["usage"] = {"input_tokens": -5}
    assert ai_moderation.parse_answer(payload, model="m").input_tokens == 0
    payload["usage"] = {"input_tokens": True}
    assert ai_moderation.parse_answer(payload, model="m").input_tokens == 0
    payload["usage"] = {"input_tokens": 12}
    assert ai_moderation.parse_answer(payload, model="m").input_tokens == 12
    payload["usage"] = "壊れた"
    assert ai_moderation.parse_answer(payload, model="m").input_tokens == 0


# --- analytics -----------------------------------------------------------


def test_analytics_day_range_and_window():
    assert analytics.day_range(3, now=datetime(2026, 12, 15, tzinfo=UTC)) == [
        "2026-12-13",
        "2026-12-14",
        "2026-12-15",
    ]
    assert len(analytics.day_range(1)) == 1
    assert len(analytics.day_range(0)) == 1  # 0 日でも今日は返す
    assert analytics.day_range(2, now=datetime(2026, 12, 15, tzinfo=UTC)) == ["2026-12-14", "2026-12-15"]
    assert analytics._window(1) == "-0 days"  # noqa: SLF001
    assert analytics._window(7) == "-6 days"  # noqa: SLF001
    assert analytics._window(-3) == "-0 days"  # noqa: SLF001


async def test_analytics_ticket_summary_zero_fills_and_skips_staff(db):
    summary = await analytics.ticket_summary(db, 5, include_staff=False)
    assert summary == {"open": 0, "closed": 0, "total": 0, "unclaimed": 0, "by_staff": []}


# --- tickets -------------------------------------------------------------


def test_tickets_support_role_states_returns_none_for_unreadable_snapshots():
    assert tickets.support_role_states_from_snapshot(None, [1]) is None
    assert tickets.support_role_states_from_snapshot({}, [1]) is None
    assert tickets.support_role_states_from_snapshot({"roles": "壊れた"}, [1]) is None


def test_tickets_support_role_states_marks_missing_and_broken_roles():
    snapshot = {
        "roles": [
            {"id": "10", "permissions": 0, "is_default": False, "managed": False},
            {"id": "壊れた", "permissions": 0},
            {"id": "11", "permissions": "壊れた", "is_default": False, "managed": False},
            {"id": "12", "permissions": 0, "is_default": "no", "managed": False},
            "文字列",
        ]
    }
    states = tickets.support_role_states_from_snapshot(snapshot, [10, 11, 12, 99])
    assert states is not None
    by_id = {state["id"]: state for state in states}
    # 読めたロールは name / permissions を持ち、壊れた値は unreadable になる（危険権限なしと読み替えない）。
    assert by_id[10]["permissions"] == []
    assert "unreadable" not in by_id[10]
    assert by_id[11]["unreadable"] is True
    assert by_id[12]["unreadable"] is True
    assert by_id[99] == {"id": 99, "exists": False}


def test_tickets_dangerous_permission_message_ignores_non_list_values():
    # 文字列を 1 文字ずつ並べない（空の一覧と同じ文面になる）。
    broken = tickets.describe_support_role("dangerous", {"permissions": "manage_guild"})
    empty = tickets.describe_support_role("dangerous", {"permissions": []})
    assert broken == empty
    assert "manage_guild" not in broken and "`m`" not in broken
    assert "`administrator`" in tickets.describe_support_role("dangerous", {"permissions": ["administrator"]})


def test_tickets_transcript_handles_attachments_and_missing_content():
    ticket = tickets.Ticket(id=1, guild_id=2, channel_id=3, user_id=4)
    text = tickets.build_transcript(
        ticket,
        [
            {"author": "A", "content": "本文", "attachments": ["https://example.com/a.png"]},
            {"author": "B", "content": "   ", "attachments": "壊れた値"},
        ],
    )
    assert "https://example.com/a.png" in text
    assert "（本文なし）" in text
    # 壊れた添付（文字列）は 1 文字ずつ URL として並べない。
    assert "- 壊" not in text and "壊れた値" not in text


def test_tickets_transcript_stops_after_the_message_limit():
    ticket = tickets.Ticket(id=1, guild_id=2, channel_id=3, user_id=4)
    messages = [{"author": f"u{index}", "content": "x"} for index in range(tickets.MAX_TRANSCRIPT_MESSAGES + 5)]
    text = tickets.build_transcript(ticket, messages)
    assert f"u{tickets.MAX_TRANSCRIPT_MESSAGES - 1}" in text
    assert f"u{tickets.MAX_TRANSCRIPT_MESSAGES}" not in text


def test_tickets_transcript_filename_is_sanitized():
    ticket = tickets.Ticket(id=7, guild_id=2, channel_id=3, user_id=4)
    assert tickets.transcript_filename(ticket) == "ticket-0007.md"
    assert tickets.transcript_filename(ticket, "#general / 雑談") == "general.md"
    assert tickets.transcript_filename(ticket, "!!!").startswith("ticket-0007")


# --- backup --------------------------------------------------------------


def test_backup_channel_changes_hides_a_hidden_channels_name():
    changes = backup._channel_changes(  # noqa: SLF001
        {"name": "秘密", "position": 2},
        {"name": "旧名", "position": 1},
        names={},
        overwrite_changes=[],
        hidden=True,
    )
    joined = "\n".join(changes)
    assert f"名前: {backup.MASKED_CHANNEL_NAME} → {backup.MASKED_CHANNEL_NAME}" in joined
    assert "秘密" not in joined
    assert "旧名" not in joined


def test_backup_channel_changes_covers_numeric_fields():
    changes = backup._channel_changes(  # noqa: SLF001
        {"slowmode_delay": "10", "bitrate": 64000, "user_limit": 5, "topic": "new", "nsfw": True},
        {"slowmode_delay": 0, "bitrate": 128000, "user_limit": 0, "topic": None, "nsfw": False},
        names={},
        overwrite_changes=[],
    )
    joined = "\n".join(changes)
    assert "低速モード: 0 秒 → 10 秒" in joined
    assert "ビットレート: 128000 → 64000 bps" in joined
    assert "人数上限: 0 → 5" in joined
    assert "トピック: 未設定 → 設定" in joined
    assert "NSFW: OFF → ON" in joined


def test_backup_channel_changes_reports_a_topic_only_as_changed():
    changes = backup._channel_changes(  # noqa: SLF001
        {"topic": "秘密の話題"},
        {"topic": "古い話題"},
        names={},
        overwrite_changes=[],
    )
    assert changes == ["トピック: 変更"]
    assert "秘密の話題" not in " ".join(changes)


def test_backup_to_int_rejects_bools_and_truncation():
    assert backup._to_int(1) == 1  # noqa: SLF001
    assert backup._to_int("2") == 2  # noqa: SLF001
    assert backup._to_int(True) is None  # noqa: SLF001
    assert backup._to_int("x") is None  # noqa: SLF001
    assert backup._to_int(None) is None  # noqa: SLF001


# --- backup: snowflake とギルド照合 ---------------------------------------


def test_backup_snowflake_id_accepts_only_positive_64bit_decimals():
    assert backup._snowflake_id(1) == 1  # noqa: SLF001
    assert backup._snowflake_id(" 123 ") == 123  # noqa: SLF001
    for value in (True, False, 0, -1, 1.5, "1_0", "1.5", "", "abc", None, [1], "9" * 21):
        assert backup._snowflake_id(value) is None  # noqa: SLF001
    assert backup._snowflake_id(backup.tuning.MAX_SNOWFLAKE) == backup.tuning.MAX_SNOWFLAKE  # noqa: SLF001
    assert backup._snowflake_id(backup.tuning.MAX_SNOWFLAKE + 1) is None  # noqa: SLF001


def test_backup_ensure_same_guild_is_fail_closed():
    # `guild` が無い旧形式は、DB の行で絞り込まれている前提で通す。
    backup.ensure_same_guild({}, 1)
    backup.ensure_same_guild({"guild": None}, 1)
    backup.ensure_same_guild({"guild": {"name": "A"}}, 1)
    backup.ensure_same_guild({"guild": {"id": 1}}, 1)
    backup.ensure_same_guild({"guild": {"id": "1"}}, 1)
    # 別ギルド・読めない ID・範囲外は拒否する（確認できないものは通さない）。
    with pytest.raises(backup.PreviewGuildMismatch):
        backup.ensure_same_guild({"guild": {"id": 2}}, 1)
    with pytest.raises(backup.PreviewGuildMismatch):
        backup.ensure_same_guild({"guild": {"id": "abc"}}, 1)
    with pytest.raises(backup.PreviewGuildMismatch):
        backup.ensure_same_guild({"guild": {"id": 0}}, 1)


def test_backup_category_label_and_bool_helpers():
    assert backup._category_label(None, {}) == "なし"  # noqa: SLF001
    assert backup._category_label("壊れた", {}) == "なし"  # noqa: SLF001
    assert backup._category_label(5, {5: "雑談"}) == "#雑談"  # noqa: SLF001
    assert backup._category_label(6, {}) == "ID 6"  # noqa: SLF001
    assert backup._to_bool(True) is True  # noqa: SLF001
    assert backup._to_bool(0) is False  # noqa: SLF001
    assert backup._to_bool("true") is None  # noqa: SLF001
    assert backup._to_text(None) is None  # noqa: SLF001
    assert backup._to_text(5) == "5"  # noqa: SLF001


async def test_backup_clear_restore_links_ignores_a_non_snowflake_id(db):
    assert await backup.clear_restore_links(db, 1, 0) == 0
    assert await backup.clear_restore_links(db, 1, 123) == 0
