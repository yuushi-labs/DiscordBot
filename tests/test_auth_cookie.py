"""`web/auth.py::load_session_id` の Cookie 検証（壊れた値でも例外にしない）。"""

from __future__ import annotations

from web.auth import load_next_token, load_session_id, new_next_token, sign_next_token, sign_session_id


def test_next_token_signature_roundtrip_and_rejects_tampering():
    token = new_next_token()
    signed = sign_next_token(token, "secret")

    assert signed.startswith(f"n2.{token}.")
    assert load_next_token(signed, "secret") == token
    assert load_next_token(f'"{signed}"', "secret") == token
    assert load_next_token(signed, "other-secret") is None
    assert load_next_token(token, "secret") is None  # 未署名
    assert load_next_token(signed, "") is None
    assert load_next_token(None, "secret") is None
    assert load_next_token("", "secret") is None
    # 署名はそのままでトークンだけ差し替えても拒否する。
    _, _, signature = signed.rpartition(".")
    assert load_next_token(f"n2.other-token.{signature}", "secret") is None
    # 旧形式（ユーザー入カのパスを直接入れた署名値）は受け付けない。
    assert load_next_token("/guilds/1/settings.abc123", "secret") is None


def test_new_next_token_is_urlsafe_and_random():
    tokens = {new_next_token() for _ in range(20)}
    assert len(tokens) == 20
    assert all(
        set(token) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_") for token in tokens
    )
    assert all("." not in token for token in tokens)


def test_load_next_token_rejects_delimiters_newlines_and_malformed_values():
    # 改行・区切り文字を含む値（改ざん・旧形式）でも例外にせず None を返す。
    for value in (
        "n2.a;b.c",
        "n2.a\r\nb.c",
        "n2.abc.\r\n",
        "n2..signature",
        "n2.onlytwo",
        "n2.a.b.c",
        "s2.token.signature",
    ):
        assert load_next_token(value, "secret") is None


def test_load_next_token_non_ascii_signature_does_not_raise():
    assert load_next_token("n2.abc123.署名é", "secret") is None
    assert load_next_token("n2.署名.abc", "secret") is None


def test_load_session_id_roundtrip():
    signed = sign_session_id("abc123", "secret")
    assert load_session_id(signed, "secret") == "abc123"
    # 別の鍵では検証できない。
    assert load_session_id(signed, "other-secret") is None


def test_load_session_id_non_ascii_signature_does_not_raise():
    # 非 ASCII を含む署名でも例外にせず None を返す
    # （compare_digest は str 同士だと非 ASCII で TypeError になるため）。
    assert load_session_id("s2.abc123.署名é", "secret") is None
    assert load_session_id("s2.署名.abc", "secret") is None


def test_load_session_id_rejects_malformed_values():
    assert load_session_id(None, "secret") is None
    assert load_session_id("", "secret") is None
    assert load_session_id("s2.onlytwo", "secret") is None
    assert load_session_id("v1.abc.def", "secret") is None
    assert load_session_id("s2..def", "secret") is None


def test_safe_next_validates_decoded_but_returns_the_original_value():
    from web.auth import safe_next

    # クエリの `%26` を保ったまま返す（二重デコードで `&` にしない）。
    target = "/guilds/1/settings?q=a%26b%23c%25d"
    assert safe_next(target) == target
    # 検証はデコード後の値で行う。
    assert safe_next("/%2F%2Fevil.example") == "/"
    assert safe_next("/%5Cevil") == "/"
    assert safe_next("/%0Aevil") == "/"
