"""`web/auth.py::load_session_id` の Cookie 検証（壊れた値でも例外にしない）。"""

from __future__ import annotations

from web.auth import load_session_id, sign_session_id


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
