"""`web/auth.py::load_session_id` の Cookie 検証（壊れた値でも例外にしない）。"""

from __future__ import annotations

from web.auth import load_next_path, load_session_id, sign_next_path, sign_session_id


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


def test_load_next_path_roundtrip_and_tamper_rejection():
    signed = sign_next_path("/guilds/123/settings", "secret")
    assert load_next_path(signed, "secret") == "/guilds/123/settings"
    assert load_next_path(f'"{signed}"', "secret") == "/guilds/123/settings"
    assert load_next_path(signed, "other-secret") is None
    assert load_next_path(f"{signed[:-1]}x", "secret") is None
    assert load_next_path("/guilds/123/settings", "secret") is None


def test_safe_next_validates_decoded_but_returns_the_original_value():
    from web.auth import safe_next

    # クエリの `%26` を保ったまま返す（二重デコードで `&` にしない）。
    target = "/guilds/1/settings?q=a%26b%23c%25d"
    assert safe_next(target) == target
    # 検証はデコード後の値で行う。
    assert safe_next("/%2F%2Fevil.example") == "/"
    assert safe_next("/%5Cevil") == "/"
    assert safe_next("/%0Aevil") == "/"
