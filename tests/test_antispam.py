from __future__ import annotations

from urllib.parse import urlsplit

from services import antispam, tuning
from services.antispam import ChannelPost, Signal


def _link_origins(links: set[str]) -> set[tuple[str, str | None]]:
    """リンク集の `(scheme, hostname)` を返す（ドメイン検証を URL のホスト厳密比較で行う）。"""
    return {(parts.scheme, parts.hostname) for parts in map(urlsplit, links)}


# シロの要求による「誤検知防止コーパス」。短い挨拶・自然な会話は類似扱いにしない。
CONVERSATION_CORPUS = (
    "おはよう 1",
    "おはよう 2",
    "草",
    "わかりました！",
    "今日もよろしく",
    "ありがとう!!",
    "おつかれさまです",
    "了解です",
    "それはいいね",
    "あとで見るね",
)


def test_detect_invite_link():
    signals = antispam.detect_signals("参加はこちら discord.gg/abc123 です")
    assert [signal.kind for signal in signals] == ["invite"]


def test_own_server_invite_is_not_flagged():
    content = "招待: https://discord.gg/ourcode"
    assert antispam.detect_signals(content, own_invite_codes={"ourcode"}) == []
    assert [s.kind for s in antispam.detect_signals(content, own_invite_codes={"other"})] == ["invite"]
    # 他サーバーの招待が混ざっていれば検知する。
    mixed = "https://discord.gg/ourcode https://discord.gg/evilcode"
    assert [s.kind for s in antispam.detect_signals(mixed, own_invite_codes={"ourcode"})] == ["invite"]


def test_detect_normal_link():
    signals = antispam.detect_signals("https://example.com/page")
    assert [signal.kind for signal in signals] == ["link"]


def test_everyone_and_mass_mention_are_exclusive():
    assert [s.kind for s in antispam.detect_signals("hi", everyone=True)] == ["everyone"]
    assert [s.kind for s in antispam.detect_signals("hi", mention_count=5)] == ["mass_mention"]
    assert [s.kind for s in antispam.detect_signals("hi", mention_count=2)] == []


def test_emoji_detection_counts_custom_and_unicode():
    assert antispam.count_emojis("😀😀") == 2
    assert antispam.count_emojis("<:party:123456789012345678>") == 1
    signals = antispam.detect_signals("test", emoji_count=8)
    assert [signal.kind for signal in signals] == ["emoji"]


def test_compound_emoji_count_as_one():
    # 家族（ZWJ 連結）・肌色修飾子・国旗・キーキャップは表示上 1 個。
    assert antispam.count_emojis("👨‍👩‍👧‍👦") == 1
    assert antispam.count_emojis("👍🏽") == 1
    assert antispam.count_emojis("🇯🇵") == 1
    assert antispam.count_emojis("1️⃣") == 1
    assert antispam.count_emojis("👨‍👩‍👧‍👦👨‍👩‍👧‍👦") == 2


def test_detect_rapid():
    now = 1000.0
    timestamps = [now - 1, now - 2, now - 3, now - 4, now - 5]
    assert antispam.detect_rapid(timestamps, now) is not None
    assert antispam.detect_rapid(timestamps[:4], now) is None


def test_detect_similar():
    assert antispam.detect_similar(["こんにちは世界"], "こんにちは世界！") is not None
    assert antispam.detect_similar(["まったく別の文章です"], "今日はいい天気ですね") is None
    assert antispam.is_similar("abc", "abc") is True


def test_total_weight_and_rule():
    signals = [Signal("invite"), Signal("emoji")]
    assert antispam.total_weight(signals) == 7.0
    assert antispam.total_weight(signals, {"invite": 1.0, "emoji": 1.0}) == 2.0
    assert antispam.combine_rule(signals) == "invite+emoji"
    assert antispam.combine_rule([]) == "none"


def test_own_invite_with_other_link_is_still_flagged():
    # 自サーバーの招待を添えても、別の URL があればリンクとして検知する。
    content = "https://discord.gg/ourcode https://example.org"
    assert [s.kind for s in antispam.detect_signals(content, own_invite_codes={"ourcode"})] == ["link"]
    # 自サーバーの招待だけの本文は引き続き除外する。
    only_own = "https://discord.gg/ourcode"
    assert antispam.detect_signals(only_own, own_invite_codes={"ourcode"}) == []


# --- ソルト（末尾ランダム文字列）対策 --------------------------------------


def test_looks_like_salt_accepts_random_identifiers():
    for token in ("a8F3kL9z", "x7K2pQ9", "9f2b1c4e", "Ab3-x9_Q", "2024abc"):
        assert antispam.looks_like_salt(token) is True, token


def test_looks_like_salt_rejects_natural_words_and_short_tokens():
    for token in ("1", "2", "!!", "server", "Discord", "ありがとう", "abc", "123456", "happy"):
        assert antispam.looks_like_salt(token) is False, token


def test_strip_salt_removes_trailing_random_token_only():
    core, salt = antispam.strip_salt("こんにちは、サーバーに参加しませんか？ a8F3kL9z")
    assert core == "こんにちは、サーバーに参加しませんか"
    assert salt == "a8F3kL9z"
    # 区切りなしで貼り付いたソルトも、核が長ければ切り離す。
    assert antispam.strip_salt("よろしくお願いしますa8F3kL9z") == ("よろしくお願いします", "a8F3kL9z")
    # 重ね付け（最大 2 個）にも対応する。
    core, salt = antispam.strip_salt("サーバーに参加しませんか a8F3kL9z x7K2pQ9")
    assert core == "サーバーに参加しませんか"
    assert "a8F3kL9z" in salt and "x7K2pQ9" in salt


def test_strip_salt_removes_leading_random_token():
    # 先頭に付けられたソルトも（核が長ければ）取り除く。
    assert antispam.strip_salt("a8F3kL9z サーバーに参加しませんか") == ("サーバーに参加しませんか", "a8F3kL9z")
    assert antispam.strip_salt("a8F3kL9zサーバーに参加しませんか") == ("サーバーに参加しませんか", "a8F3kL9z")
    assert antispam.is_similar("a8F3kL9z サーバーに参加しませんか", "x7K2pQ9 サーバーに参加しませんか") is True
    # 数字だけ・短い語はソルト扱いしない（`1 おはよう` が化けない）。
    assert antispam.strip_salt("1 おはよう") == ("1 おはよう", "")
    assert antispam.is_similar("1 おはよう", "2 おはよう") is False


def test_strip_salt_keeps_natural_short_messages():
    for text in ("おはよう 1", "おはよう 2", "ありがとう!!", "草", "わかりました！", "今日は2024年12月12日"):
        assert antispam.strip_salt(text) == (text, ""), text
    # 英語の自然な文も末尾の単語を削らない。
    assert antispam.strip_salt("I love this server") == ("I love this server", "")


def test_salted_similar_messages_are_detected():
    # ⑥ 同じ文面に別のソルトを付けても類似として検知する。
    base = "こんにちは、Discordサーバーに参加しませんか？"
    assert antispam.is_similar(f"{base} a8F3kL9z", f"{base} x7K2pQ9") is True
    # ソルト付きの短い文（核 6 文字）も、両方にソルトがあれば検知する。
    assert antispam.is_similar("参加しませんか a8F3kL9z", "参加しませんか x7K2pQ9") is True
    # 長い核は緩い閾値で、末尾が少し違っても同系統として拾う。
    assert (
        antispam.is_similar(
            "無料で配布中です。今すぐこちらのサーバーへお越しください a8F3kL9z",
            "無料で配布中です。今すぐこちらのサーバーへお越しください！ x7K2pQ9",
        )
        is True
    )


def test_short_greetings_are_not_similar():
    # ① 短い挨拶・相槌はソルトが無ければ類似にしない（従来の厳しい閾値のまま）。
    for left in CONVERSATION_CORPUS:
        for right in CONVERSATION_CORPUS:
            if left == right:
                continue
            assert antispam.is_similar(left, right) is False, (left, right)


def test_detect_similar_ignores_conversation_corpus():
    # ① 会話コーパスを履歴に入れても、類似文の連投にならない。
    for content in CONVERSATION_CORPUS:
        others = [item for item in CONVERSATION_CORPUS if item != content]
        assert antispam.detect_similar(others, content) is None, content


def test_normal_long_messages_are_not_similar():
    assert (
        antispam.is_similar(
            "今日の科学部の活動は体育館で行います。体操服を持ってきてください。",
            "明日の数学の宿題は教科書の 42 ページから 48 ページまでです。",
        )
        is False
    )


# --- 複数人の分散スパム（クロスユーザー連投） -----------------------------


def _posts(*entries: tuple[int, str, float]) -> list[ChannelPost]:
    return [ChannelPost(author_id=author, content=content, timestamp=stamp) for author, content, stamp in entries]


def test_cross_spam_detected_for_salted_similar_cluster():
    # ④ 3 人が末尾ランダム文字列付きの類似スパムを送ったらクラスタ検知する。
    history = _posts(
        (1, "無料配布中です。今すぐこちらへ a8F3kL9z", 100.0),
        (2, "無料配布中です。今すぐこちらへ x7K2pQ9", 101.5),
    )
    cluster = antispam.detect_cross_spam(
        history, author_id=3, content="無料配布中です。今すぐこちらへ m4N8vB2", now=103.0
    )
    assert cluster is not None
    assert cluster.author_ids == (1, 2, 3)
    assert cluster.kind == "similar"
    assert "3 人" in cluster.detail


def test_cross_spam_requires_minimum_users():
    # 2 人だけでは（既定の 3 人に届かないので）発火しない。
    history = _posts((1, "無料配布中です。今すぐこちらへ a8F3kL9z", 100.0))
    assert (
        antispam.detect_cross_spam(history, author_id=2, content="無料配布中です。今すぐこちらへ x7K2pQ9", now=101.0)
        is None
    )
    # 4 人目のしきい値なら 3 人でも足りない。
    history = _posts(
        (1, "無料配布中です。今すぐこちらへ a8F3kL9z", 100.0),
        (2, "無料配布中です。今すぐこちらへ x7K2pQ9", 101.0),
    )
    cluster = antispam.detect_cross_spam(
        history,
        author_id=3,
        content="無料配布中です。今すぐこちらへ m4N8vB2",
        now=102.0,
        min_users=4,
    )
    assert cluster is None


def test_cross_spam_not_fired_by_count_alone():
    # ⑤ 4 人が短時間に普通の別々の会話を連投しても発火しない。
    history = _posts(
        (1, "おはよう 1", 100.0),
        (2, "今日もよろしく", 100.4),
        (3, "わかりました！", 100.9),
        (4, "それはいいね", 101.2),
    )
    assert antispam.detect_cross_spam(history, author_id=5, content="おつかれさまです", now=101.6) is None


def test_cross_spam_excludes_unrelated_talkers_from_cluster():
    # クラスタに一致した投稿者だけを返す（同じ時間帯に普通に会話していた人は含めない）。
    history = _posts(
        (1, "無料配布中です。今すぐこちらへ a8F3kL9z", 100.0),
        (2, "今日の部活どうする？", 100.5),
        (3, "無料配布中です。今すぐこちらへ x7K2pQ9", 101.0),
    )
    cluster = antispam.detect_cross_spam(
        history, author_id=4, content="無料配布中です。今すぐこちらへ m4N8vB2", now=101.5
    )
    assert cluster is not None
    assert cluster.author_ids == (1, 3, 4)
    assert 2 not in cluster.author_ids


def test_cross_spam_detected_for_shared_link():
    # 文面が違っても、同じ外部リンクを 4 人が貼ればクラスタとして検知する
    # （通常の URL はイベント中の共有を誤検知しないよう 3 人では発火しない）。
    history = _posts(
        (1, "見てこれ https://evil.example/join", 100.0),
        (2, "登録はここから https://evil.example/join", 100.8),
        (3, "まだ間に合う https://evil.example/join", 101.0),
    )
    cluster = antispam.detect_cross_spam(history, author_id=4, content="ここから https://evil.example/join", now=101.2)
    assert cluster is not None
    assert cluster.kind == "link"
    assert cluster.author_ids == (1, 2, 3, 4)


def test_popular_link_shared_by_three_is_not_flagged():
    # イベント中に同じ動画リンクを 3 人が貼るのは spam ではない。
    history = _posts(
        (1, "これ面白い https://youtu.be/abc123", 100.0),
        (2, "見た https://youtu.be/abc123", 100.4),
    )
    assert (
        antispam.detect_cross_spam(history, author_id=3, content="おすすめ https://youtu.be/abc123", now=101.2) is None
    )


def test_foreign_invite_cluster_needs_three_users():
    # 他サーバーの招待は宣伝の典型なので 3 人で検知する。
    history = _posts(
        (1, "招待 https://discord.gg/evilcode", 100.0),
        (2, "こちら https://discord.gg/evilcode", 100.5),
    )
    cluster = antispam.detect_cross_spam(history, author_id=3, content="どうぞ https://discord.gg/evilcode", now=101.0)
    assert cluster is not None
    assert cluster.kind == "link"
    assert cluster.author_ids == (1, 2, 3)


def test_unverified_invites_are_not_matched():
    # 招待一覧を取得できないとき（include_invites=False）は招待で加点しない。
    history = _posts(
        (1, "招待 https://discord.gg/xyz987", 100.0),
        (2, "こちら https://discord.gg/xyz987", 100.5),
    )
    assert (
        antispam.detect_cross_spam(
            history, author_id=3, content="どうぞ https://discord.gg/xyz987", now=101.0, include_invites=False
        )
        is None
    )


def test_two_different_links_are_not_summed():
    # 別々のリンクを 1 人ずつ貼っただけでは、人数を足し合わせて 1 つのクラスタにしない。
    # 現在の投稿者が両方を貼り、過去の 2 人が片方、別の 1 人がもう片方を貼る（全体では 4 人）。
    # リンク別に見ると 3 人と 2 人で、通常 URL のしきい値（4 人）には届かない。
    history = _posts(
        (1, "A https://one.example/a", 100.0),
        (2, "A も https://one.example/a", 100.5),
        (3, "B はこちら https://two.example/b", 100.8),
    )
    assert (
        antispam.detect_cross_spam(
            history, author_id=4, content="A と B https://one.example/a https://two.example/b", now=101.0
        )
        is None
    )
    # 同じ入力でも、1 つのリンクの投稿者がしきい値に達していれば検知する（実装の正例）。
    history = _posts(
        (1, "A https://one.example/a", 100.0),
        (2, "A も https://one.example/a", 100.5),
        (3, "A だよ https://one.example/a", 100.8),
    )
    cluster = antispam.detect_cross_spam(
        history, author_id=4, content="A と B https://one.example/a https://two.example/b", now=101.0
    )
    assert cluster is not None
    assert cluster.author_ids == (1, 2, 3, 4)


def test_same_short_reply_is_not_cross_user_spam():
    # 13: 3 人が同じ短い相槌（草・おはよう）を返すのは会話であって分散スパムではない。
    for reply in ("草", "おはよう", "w", "ありがとう"):
        history = _posts((1, reply, 100.0), (2, reply, 100.3))
        assert antispam.detect_cross_spam(history, author_id=3, content=reply, now=100.6) is None, reply


def test_identical_long_messages_are_cross_user_spam():
    # 長い同一文を 3 人が連投するのは分散スパム。
    body = "無料でDiscordサーバーを配布しています。今すぐこちらのリンクから参加してください。"
    history = _posts((1, body, 100.0), (2, body, 100.4))
    cluster = antispam.detect_cross_spam(history, author_id=3, content=body, now=100.8)
    assert cluster is not None
    assert cluster.author_ids == (1, 2, 3)


def test_salted_short_cores_are_cross_user_spam():
    # 短い核でも、両方にソルトが付いていればコピペとみなす。
    history = _posts((1, "参加しませんか a8F3kL9z", 100.0), (2, "参加しませんか x7K2pQ9", 100.4))
    cluster = antispam.detect_cross_spam(history, author_id=3, content="参加しませんか m4N8vB2", now=100.8)
    assert cluster is not None
    assert cluster.author_ids == (1, 2, 3)


def test_unsalted_long_follow_up_is_not_similar():
    # 10: 前の文を引用して続きを書いただけの投稿は類似扱いにしない。
    quoted = "今日の部活は体育館で行います。体操服を持ってきてください。"
    longer = quoted + "あと、飲み物も忘れずに持ってきてください。補欠の人は見学で大丈夫です。"
    assert antispam.is_similar(quoted, longer) is False


def test_url_case_handling():
    # 9: ホストの大文字小文字は同一視し、パス・クエリの大文字小文字は区別する。
    assert antispam.extract_links("https://Example.COM/A") == {"https://example.com/A"}
    assert antispam.extract_links("https://example.com/A") != antispam.extract_links("https://example.com/a")
    assert antispam.extract_links("https://example.com/x?id=ABC") != antispam.extract_links(
        "https://example.com/x?id=abc"
    )


def test_cross_spam_ignores_own_server_invite():
    # 自サーバーの招待をみんなが貼るのはスパムではない。
    history = _posts(
        (1, "招待 https://discord.gg/ourcode", 100.0),
        (2, "こちら https://discord.gg/ourcode", 100.5),
    )
    assert (
        antispam.detect_cross_spam(
            history,
            author_id=3,
            content="どうぞ https://discord.gg/ourcode",
            now=101.0,
            own_invite_codes={"ourcode"},
        )
        is None
    )


def test_cross_spam_ignores_messages_outside_window():
    history = _posts(
        (1, "無料配布中です。今すぐこちらへ a8F3kL9z", 50.0),
        (2, "無料配布中です。今すぐこちらへ x7K2pQ9", 60.0),
    )
    assert (
        antispam.detect_cross_spam(history, author_id=3, content="無料配布中です。今すぐこちらへ m4N8vB2", now=200.0)
        is None
    )


def test_cross_spam_ignores_same_author_repeats():
    # 同一人物の連投は個人単位の similar / rapid で扱う（ここでは発火しない）。
    history = _posts(
        (1, "無料配布中です。今すぐこちらへ a8F3kL9z", 100.0),
        (1, "無料配布中です。今すぐこちらへ x7K2pQ9", 100.5),
    )
    assert (
        antispam.detect_cross_spam(history, author_id=1, content="無料配布中です。今すぐこちらへ m4N8vB2", now=101.0)
        is None
    )


def test_cross_spam_rejects_invalid_min_users():
    try:
        antispam.detect_cross_spam([], author_id=1, content="x", now=0.0, min_users=1)
    except ValueError as exc:
        assert "min_users" in str(exc)
    else:  # pragma: no cover - 例外が出なければ失敗
        raise AssertionError("min_users=1 は ValueError にすべき")


def test_extract_links_normalizes():
    assert antispam.extract_links("https://Example.com/page/") == {"https://example.com/page"}
    assert antispam.extract_links("http://example.com") == {"https://example.com"}
    assert antispam.extract_links("https://discord.gg/abc123") == {"invite:abc123"}
    assert antispam.extract_links("https://discord.gg/abc123", own_invite_codes={"abc123"}) == set()
    assert antispam.extract_links("リンクなし") == set()


def test_long_salts_do_not_hide_matching_cores():
    # 5: ソルトの長さが違っても、核が同じなら比較する（前置フィルタは核の長さで見る）。
    short = "参加しませんか a8F3kL9z"
    long = "参加しませんか a8F3kL9zx7K2pQ9m4N8vB2c5D6e7Fg8H9j0K x7K2pQ9m4N8vB2c5D6e7Fg8H9j0K"
    assert len(long) > len(short) * 4
    history = _posts((1, long, 100.0), (2, "参加しませんか x7K2pQ9", 100.4))
    cluster = antispam.detect_cross_spam(history, author_id=3, content=short, now=100.8)
    assert cluster is not None
    assert cluster.author_ids == (1, 2, 3)


def test_malformed_urls_are_not_link_keys():
    # 6: ホストが無い・壊れた URL は比較キーにしない（共有しても加点しない）。
    assert antispam.extract_links("https://") == set()
    assert antispam.extract_links("https:///path") == set()
    history = _posts((1, "https://", 100.0), (2, "https://", 100.4), (3, "https://", 100.8))
    assert antispam.detect_cross_spam(history, author_id=4, content="https://", now=101.0) is None


def test_url_containing_invite_text_is_not_an_invite():
    # 7: 別サイトのパス・クエリに招待の文字列があっても、その URL は通常リンクとして扱う。
    links = antispam.extract_links("https://example.com/?u=https://discord.gg/abc123")
    assert ("https", "example.com") in _link_origins(links)
    assert antispam._is_invite_url("https://discord.gg/abc123") is True
    assert antispam._is_invite_url("https://example.com/?u=https://discord.gg/abc123") is False


def test_two_qualifying_link_groups_are_described_separately():
    # 8: 2 つのリンクが別々に人数を満たしたら、1 つのリンクの人数としてまとめない。
    history = _posts(
        (1, "A https://one.example/a", 100.0),
        (2, "A https://one.example/a", 100.2),
        (3, "A https://one.example/a", 100.4),
        (4, "B https://two.example/b", 100.6),
        (5, "B https://two.example/b", 100.8),
        (6, "B https://two.example/b", 101.0),
    )
    cluster = antispam.detect_cross_spam(
        history,
        author_id=7,
        content="A B https://one.example/a https://two.example/b",
        now=101.2,
    )
    assert cluster is not None
    assert "複数のリンク" in cluster.detail
    assert "最大 4 人" in cluster.detail


def test_near_identical_unsalted_ads_are_cross_user_spam():
    # 10: ソルトが無くても、長い宣伝文が 1 文字違いなら分散スパムとして検知する。
    base = "無料でDiscordサーバーを配布しています。今すぐこちらのリンクから参加してください。限定10名です。"
    variants = [base, base.replace("限定10名", "限定11名"), base.replace("限定10名", "限定12名")]
    history = _posts((1, variants[0], 100.0), (2, variants[1], 100.4))
    cluster = antispam.detect_cross_spam(history, author_id=3, content=variants[2], now=100.8)
    assert cluster is not None
    assert cluster.author_ids == (1, 2, 3)


def test_very_long_texts_are_compared_exactly_only():
    # 14: 長文はファジー比較をせず完全一致だけ（イベントループを止めない）。
    base = "あ" * 700
    assert antispam.is_similar(base, base) is True
    assert antispam.is_similar(base, base[:-1] + "い") is False


def test_nested_invite_inside_another_url_is_not_an_invite():
    # 9: 別サイトの URL の中に招待の文字列があっても、招待キーは作らない（通常リンクだけ）。
    links = antispam.extract_links("https://example.com/?u=https://discord.gg/abc123")
    assert not any(link.startswith("invite:") for link in links)
    assert ("https", "example.com") in _link_origins(links)
    # 招待ルートだけを招待として扱う（`/invite` で始まる別ページは通常リンク）。
    assert antispam._invite_code_of("https://discord.com/invite/abc123") == "abc123"
    assert antispam._invite_code_of("https://discord.com/invite-guide") is None
    assert antispam.extract_links("https://discord.com/invite-guide") == {"https://discord.com/invite-guide"}


def test_invalid_authorities_are_not_link_keys():
    # 10: ホストの無い権限部・不正なポートは比較キーにしない。
    assert antispam.extract_links("https://:8080") == set()
    assert antispam.extract_links("https://example.com:abc/path") == set()
    assert antispam.extract_links("https://example.com:99999/path") == set()


def test_ipv6_urls_are_normalized():
    # 29: IPv6 ホストの閉じ括弧を落とさない（末尾スラッシュの有無は同一視）。
    assert antispam.extract_links("http://[::1]") == {"https://[::1]"}
    assert antispam.extract_links("http://[::1]/") == {"https://[::1]"}


def test_very_long_near_matches_are_not_cross_user_spam():
    # 2: 長文（600 文字超）は完全一致だけ。1 文字違いではクラスタにしない。
    base = "無料配布中です。" + "あ" * 700
    history = _posts((1, base, 100.0), (2, base, 100.4))
    cluster = antispam.detect_cross_spam(history, author_id=3, content=base[:-1] + "い", now=100.8)
    assert cluster is None
    # 完全一致なら（長文でも）検知する。
    assert antispam.detect_cross_spam(history, author_id=3, content=base, now=100.8) is not None


def test_invite_requires_exact_supported_path():
    # 10: 余分なパスが続くものは同じ招待として数えない（完全な URL・スキーム無しの両方）。
    assert antispam.extract_links("https://discord.gg/abc/def") == {"https://discord.gg/abc/def"}
    assert antispam.extract_links("discord.gg/abc/def") == set()
    assert antispam.extract_links("https://discord.com/invite/abc/def") == {"https://discord.com/invite/abc/def"}
    assert antispam.extract_links("discord.com/invite/abc/def") == set()
    # 末尾スラッシュ・スキーム無しの正しい形は招待として扱う。
    assert antispam.extract_links("discord.gg/abc/") == {"invite:abc"}
    assert antispam.extract_links("ほら discord.gg/xyz987 だよ") == {"invite:xyz987"}


def test_bracketed_urls_match_bare_urls():
    # 11: 角括弧で囲んだ URL も素の URL と同じキーになる（IPv6 の閉じ括弧は残す）。
    assert antispam.extract_links("[https://example.com]") == antispam.extract_links("https://example.com")
    assert antispam.extract_links("[http://[::1]]") == {"https://[::1]"}


def test_long_limit_is_applied_to_the_core():
    # 12: 長文の上限（600 文字）はソルトを除いた正規化後の核で判定する。
    core = "無料配布中です。" + "あ" * 578  # 585 文字
    salt = "a8F3kL9zx7K2pQ9m4N8vB2c5D6e7Fg8H9j0K"  # 34 文字（ソルトの上限内）
    # ソルト込みで 600 文字を超えても、核は上限未満なので比較する。
    assert len(f"{core} {salt}") > tuning.SIMILARITY_MAX_COMPARE_CHARS
    # 核は 1 文字だけ違う（完全一致の実装では通らない。ファジー比較が効いていること）。
    near_core = core[:-1] + "い"
    assert antispam.is_similar_cross_user(f"{core} {salt}", f"{near_core} x7K2pQ9") is True
    # 核そのものが上限を超えるものは完全一致だけ。
    long_core = "無料配布中です。" + "あ" * 600
    assert antispam.is_similar_cross_user(long_core, long_core[:-1] + "い") is False


def test_wrapped_link_with_literal_bracket_matches_bare():
    # 5-3: 角括弧で囲んだ URL でも、URL の中に `[` がある場合に素の URL と同じキーになる。
    assert antispam.extract_links("[https://example.com/?q=[x]]") == antispam.extract_links(
        "https://example.com/?q=[x]"
    )
    assert antispam.extract_links("https://example.com/a[b]") == {"https://example.com/a[b]"}


def test_wrapped_ipv6_urls_match_bare_urls():
    # 6-3: パス・クエリ付き・ユーザー情報付きの IPv6 URL でも、角括弧の有無でキーが変わらない。
    for bare in ("http://[::1]", "http://[::1]/p", "http://[::1]/?q=1", "http://user@[::1]"):
        assert antispam.extract_links(f"[{bare}]") == antispam.extract_links(bare), bare
        assert antispam.extract_links(bare), bare


def test_query_bracket_variants_are_different_links():
    # 7-10: クエリの `]` の有無で URL が違えば、同じリンクとして数えない。
    assert antispam.extract_links("https://example.com/?q=[x]") != antispam.extract_links("https://example.com/?q=[x")


def test_wrapped_url_with_trailing_punctuation_matches_bare():
    # 9: `[URL]。` のように括弧の外に句読点が付いても、素の URL と同じキーになる。
    assert antispam.extract_links("[https://example.com/path]。") == antispam.extract_links("https://example.com/path")
    # 囲んだ自サーバー招待も自サーバーのものとして除外される。
    assert antispam.extract_links("[discord.gg/ourcode]。", own_invite_codes={"ourcode"}) == set()


def test_schemeless_invite_with_another_path_is_not_an_invite():
    # スキーム無しでも、コードの後ろに別のパスが続くものは招待として扱わない。
    assert antispam.extract_links("discord.gg/abc/_archive") == set()
    assert antispam.extract_links("discord.com/invite/abc/_archive") == set()
    # 末尾スラッシュだけは引き続き招待として扱う。
    assert antispam.extract_links("discord.gg/abc/") == {"invite:abc"}
    assert antispam.extract_links("discord.com/invite/abc/") == {"invite:abc"}
    assert antispam.extract_links("ほら discord.gg/xyz987 だよ") == {"invite:xyz987"}


def test_wrapped_url_keeps_explicit_query_tail():
    # 角括弧の内側は URL の一部。囲みを外したあとに句読点を削り直さない。
    wrapped_bang = antispam.extract_links("[https://example.com/?q=abc!]")
    wrapped_plain = antispam.extract_links("[https://example.com/?q=abc]")
    assert len(wrapped_bang) == 1 and next(iter(wrapped_bang)).endswith("?q=abc!")
    assert len(wrapped_plain) == 1 and next(iter(wrapped_plain)).endswith("?q=abc")
    assert wrapped_bang != wrapped_plain
    # 囲みの外側の句点は引き続き落とす。
    assert antispam.extract_links("[https://example.com/path]。") == {"https://example.com/path"}


def test_masked_link_display_name_is_not_body_similarity():
    # 表示名だけが同じで URL が別々の 3 人を「同じ文面」と見なさない。
    history = _posts(
        (1, "[Meeting agenda](https://example.com/a)", 100.0),
        (2, "[Meeting agenda](https://example.com/b)", 100.5),
    )
    assert (
        antispam.detect_cross_spam(
            history,
            author_id=3,
            content="[Meeting agenda](https://example.com/c)",
            now=101.0,
        )
        is None
    )
    # リンクの外の本文が同じなら、表示名が同じでも引き続き検知する。
    body = "会議の資料をまとめました。みんなで確認してください"
    history = _posts(
        (1, f"{body} [Meeting agenda](https://example.com/a)", 100.0),
        (2, f"{body} [Meeting agenda](https://example.com/b)", 100.5),
    )
    assert (
        antispam.detect_cross_spam(
            history, author_id=3, content=f"{body} [Meeting agenda](https://example.com/c)", now=101.0
        )
        is not None
    )


def test_same_user_similarity_compares_core_when_full_text_exceeds_limit():
    # 同一ユーザーの既定経路でも、ソルト付きで全文が上限を超えただけなら核で比較する。
    core = "無料配布中です。" + "あ" * 578  # 585 文字
    salt = "a8F3kL9zx7K2pQ9m4N8vB2c5D6e7Fg8H9j0K"
    left = f"{core} {salt}"
    right = f"{core} x7K2pQ9"
    assert len("".join(left.split())) > tuning.SIMILARITY_MAX_COMPARE_CHARS
    assert antispam.is_similar(left, right) is True
    # 核も上限を超える場合は完全一致だけ（1 文字違いは類似としない）。
    long_core = "無料配布中です。" + "あ" * 600
    assert antispam.is_similar(long_core, long_core[:-1] + "い") is False


def test_invite_in_other_site_url_path_is_not_an_invite():
    # 別サイトの URL のパス・クエリにある招待文字列は招待として数えない
    # （通常 URL としてリンクだけが付く。以前は招待＋リンクの二重加点になっていた）。
    for content in (
        "https://example.com/discord.gg/abc",
        "https://example.com/?u=https://discord.gg/abc123",
        "https://example.com/discord.com/invite/abc",
    ):
        assert antispam.extract_invite_codes(content) == [], content
        assert antispam.has_foreign_invite(content) is False, content
        assert [signal.kind for signal in antispam.detect_signals(content)] == ["link"], content
    # 本物の招待 URL とスキーム無しの招待は従来どおり拾う。
    assert antispam.extract_invite_codes("https://discord.gg/abc") == ["abc"]
    assert antispam.extract_invite_codes("discord.gg/abc") == ["abc"]
    assert [signal.kind for signal in antispam.detect_signals("https://discord.gg/abc")] == ["invite"]


def test_formatted_invite_wrappers_are_detected():
    # Discord のスポイラー囲み・全角括弧に包まれた招待も招待として拾う
    # （囲みが招待コードの一部になり、判定から漏れていた）。
    for content in (
        "||https://discord.gg/abc123||",
        "https://discord.gg/abc123||",
        "（https://discord.gg/abc123）",
        "https://discord.gg/abc123）。",
        "||https://discord.gg/abc123。||",
    ):
        assert antispam.extract_invite_codes(content) == ["abc123"], content
        assert antispam.has_foreign_invite(content) is True, content
    # 囲まれた自サーバー招待は自サーバーのものとして除外される。
    assert antispam.has_foreign_invite("||https://discord.gg/ourcode||", own_codes={"ourcode"}) is False
    assert antispam.extract_links("||https://discord.gg/ourcode||", own_invite_codes={"ourcode"}) == set()
    # 別サイト URL 内の招待文字列は、囲まれていても招待にしない。
    assert antispam.extract_invite_codes("||https://example.com/discord.gg/abc123||") == []


def test_wrapped_url_with_inner_sentence_punctuation_matches_bare():
    # 4: `[URL。]` のように囲みの内側に句読点が入っても、素の URL と同じキーにする
    # （ASCII の `!` はクエリの一部なので残す。`test_wrapped_url_keeps_explicit_query_tail`）。
    for wrapped in (
        "[https://example.com/path。]",
        "[https://example.com/path、]",
        "[https://example.com/path！]",
    ):
        assert antispam.extract_links(wrapped) == antispam.extract_links("https://example.com/path"), wrapped
    # 囲まれた招待も、内側の句読点があれば招待として扱う。
    assert antispam.extract_invite_codes("[https://discord.gg/abc123。]") == ["abc123"]
    assert antispam.extract_links("[https://discord.gg/abc123。]") == {"invite:abc123"}
    # 囲みの内側のクエリ記号は落とさない。
    assert antispam.extract_links("[https://example.com/?q=abc!]") != antispam.extract_links(
        "[https://example.com/?q=abc]"
    )
