"""同一サイト内へのリダイレクト先検証（オープンリダイレクト対策・CodeQL `py/url-redirection` 対応）。

`_safe_redirect_url()` は `/` 始まりで `//`・バックスラッシュ・制御文字を含まず、
`urlsplit` の scheme/netloc が空の相対パスだけを通して `path`/`query` から組み直す。
"""

from __future__ import annotations

import logging
from urllib.parse import urlsplit

from fastapi.responses import RedirectResponse

# 既存のログ出力（logger="web.app"）とテスト（caplog の logger="web.app"）の互換性のため、
# モジュール名ではなく従来のロガー名を維持する。
logger = logging.getLogger("web.app")


def _internal_redirect_path(target: str) -> str | None:
    """同一サイト内の相対パスなら `path`/`query` から組み直した値を返し、そうでなければ `None`。"""
    if not target or not target.startswith("/") or target.startswith("//"):
        return None
    if "\\" in target:
        return None
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in target):
        return None
    parts = urlsplit(target)
    if parts.scheme or parts.netloc or parts.path.startswith("//"):
        return None
    rebuilt = "/" + parts.path.lstrip("/")
    if parts.query:
        rebuilt = rebuilt + "?" + parts.query
    return rebuilt


def _safe_redirect_url(target: str, *, default: str = "/") -> str:
    """`RedirectResponse` に渡すリダイレクト先を同一サイト内の相対パスに限定する。

    外部サイトへのオープンリダイレクト（CWE-601）を防ぐため、次をすべて満たす値だけを通す。

    - `/` で始まる（`https://...` や `javascript:...` などの絶対 URL を拒否する）
    - `//` で始まらない（`//evil.example` のようなプロトコル相対 URL を拒否する）
    - バックスラッシュ `\\` を含まない（ブラウザは `\\` を `/` として扱うことがあり、`/\\evil.example` が外部へ抜ける）
    - 改行・タブを含む制御文字（0x00–0x1F, 0x7F）を含まない（ヘッダーへの注入も防ぐ）
    - `urlsplit` の結果に scheme や netloc を持たない

    不正な値は `default`（既定 `/`）を返す。`default` 自体も同じ基準で検証し、それも不正なら
    最後は定数の `/` に戻す。拒否したときは警告ログを残す（値を 200 文字までに切って `%r` で出す）。
    """
    path = _internal_redirect_path(target)
    if path is not None:
        return path
    logger.warning("安全でないリダイレクト先を拒否しました: target=%r", target[:200])
    fallback = _internal_redirect_path(default)
    if fallback is not None:
        return fallback
    logger.warning("リダイレクトの既定先も安全でないため / へ戻します: default=%r", default[:200])
    return "/"


def _redirect(target: str, *, default: str = "/") -> RedirectResponse:
    """同一サイト内への 302 リダイレクトを返す。URL は `_safe_redirect_url` で検証する。"""
    return RedirectResponse(_safe_redirect_url(target, default=default), status_code=302)
