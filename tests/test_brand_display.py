"""ユーザー向け表示名が `Moriq` に統一されていることの回帰テスト（Issue #23）。

内部シンボル（`main.DiscordBot` クラス）・リポジトリ slug・DB パスは互換性のため
旧名のまま残す。ここでは「利用者の目に触れる文字列」だけを検証する。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import discord
import pytest
from fastapi.testclient import TestClient

from cogs.setup import dashboard_embed
from config.settings import load_settings
from main import DiscordBot
from services.guild_settings import GuildSettings
from web.app import create_app
from web.config import WebSettings

ROOT = Path(__file__).resolve().parent.parent

OLD_BRAND = "DiscordBot"
NEW_BRAND = "Moriq"
TEMPLATES = ROOT / "web" / "templates"


class UnusedOAuth:
    """ログイン画面の描画だけを見るので、OAuth 呼び出しは起きない。"""

    def authorize_url(self, state: str) -> str:
        return f"https://discord.com/oauth2/authorize?client_id=test&state={state}"

    async def exchange_code(self, code: str) -> str:  # pragma: no cover - 未使用
        raise AssertionError("使われない")

    async def fetch_user(self, token: str) -> dict:  # pragma: no cover - 未使用
        raise AssertionError("使われない")

    async def fetch_guilds(self, token: str) -> list[dict]:  # pragma: no cover - 未使用
        raise AssertionError("使われない")


def _web_settings(tmp_path: Path) -> WebSettings:
    return WebSettings(
        db_path=tmp_path / "web.db",
        client_id="client-id",
        client_secret="client-secret",
        redirect_uri="http://testserver/auth/callback",
        session_secret="test-session-secret",
        dev_token="",
    )


def _string_constants(path: Path) -> list[str]:
    """実行時の文字列定数を AST から拾う（型注釈・import のシンボルは含まれない）。"""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)]


def test_readme_uses_new_brand_and_notes_old_name():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    lines = text.splitlines()
    assert lines[0] == f"# {NEW_BRAND}"
    assert f"旧名: {OLD_BRAND}" in text


def test_spec_title_uses_new_brand_and_keeps_history():
    text = (ROOT / "SPEC.md").read_text(encoding="utf-8")
    lines = text.splitlines()
    assert lines[0] == f"# {NEW_BRAND} 仕様書（SPEC）"
    # リポジトリ slug と過去の決定履歴は履歴・互換性の情報なので旧名のまま残す。
    assert f"- 名称: **{NEW_BRAND}**" in text
    assert "`yuushi-labs/DiscordBot`" in text
    # 今回の名称変更そのものが決定履歴に残っていること。
    assert f"| 2026-12-12 | **ユーザー向け表示名を `{NEW_BRAND}` に統一（Issue #23）**" in text


def test_setup_dashboard_embed_title_is_rebranded():
    embed = dashboard_embed(GuildSettings(guild_id=1))
    assert embed.title is not None
    assert embed.title.startswith(f"⚙️ {NEW_BRAND} セットアップ")
    assert OLD_BRAND not in embed.title


def test_fastapi_app_title_is_rebranded(tmp_path):
    app = create_app(settings=_web_settings(tmp_path), oauth_client=UnusedOAuth())
    assert app.title == f"{NEW_BRAND} ダッシュボード"


def test_login_page_shows_new_brand(tmp_path):
    app = create_app(settings=_web_settings(tmp_path), oauth_client=UnusedOAuth())
    with TestClient(app) as client:
        page = client.get("/login")
    assert page.status_code == 200
    assert f"{NEW_BRAND} ダッシュボード" in page.text
    assert OLD_BRAND not in page.text


def test_templates_carry_no_old_brand():
    """base.html など、ログイン後にしか描画されない画面も含めて全テンプレートを確認する。"""
    templates = sorted(TEMPLATES.rglob("*.html"))
    assert templates, "テンプレートが見つからない"
    for path in templates:
        assert OLD_BRAND not in path.read_text(encoding="utf-8"), path.relative_to(ROOT)
    # logout.html は base.html を継承するので、ブランド表示は base.html 側で担保する。
    for name in ("base.html", "login.html"):
        assert NEW_BRAND in (TEMPLATES / name).read_text(encoding="utf-8"), name


TITLE_BLOCK = re.compile(r"{%\s*block title\s*%\}(.*?){%\s*endblock\s*%}", re.DOTALL)


def test_page_title_blocks_do_not_repeat_the_brand():
    """`base.html` が ` · Moriq` を付けるので、各ページの block title はページ名だけにする。

    複数行の block（改行をはさんでブランドを書く形）も見逃さないよう、
    block の中身をまとめて取り出して検査する。
    """
    for path in sorted(TEMPLATES.rglob("*.html")):
        if path.name == "base.html":
            continue
        text = path.read_text(encoding="utf-8")
        for match in TITLE_BLOCK.finditer(text):
            content = match.group(1)
            assert NEW_BRAND not in content, f"{path.relative_to(ROOT)}: {content.strip()}"
            assert "ダッシュボード" not in content, f"{path.relative_to(ROOT)}: {content.strip()}"


@pytest.mark.parametrize(
    "source_path",
    sorted(
        str(path)
        for path in list(ROOT.glob("*.py"))
        + [item for folder in ("cogs", "web", "services", "config") for item in (ROOT / folder).rglob("*.py")]
    ),
)
def test_user_facing_string_constants_avoid_old_brand(source_path):
    """Embed・コマンド説明・監査ログ理由などの文字列に旧名を残さない。

    `from main import DiscordBot` や `bot: DiscordBot` のような内部シンボルは
    文字列ではないため、AST の文字列定数だけを見る（docstring も対象）。
    """
    for value in _string_constants(Path(source_path)):
        assert OLD_BRAND not in value, f"{source_path}: {value[:120]}"


def test_internal_compatibility_is_preserved(monkeypatch):
    """表示名の変更で既存環境を壊さない（クラス名・DB 既定パス）。"""
    assert issubclass(DiscordBot, discord.ext.commands.Bot)
    # 手元の `.env` に DB_PATH があっても既定値の検証がぶれないようにする。
    monkeypatch.setattr("config.settings.load_dotenv", lambda *args, **kwargs: False)
    monkeypatch.setenv("DISCORD_TOKEN", "dummy-token")
    monkeypatch.delenv("DB_PATH", raising=False)
    assert load_settings().db_path == Path("data/discordbot.db")
    assert WebSettings().db_path == Path("data/discordbot.db")
