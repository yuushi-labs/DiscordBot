"""Cog の Embed・メンション・長さの横断チェック（横並び点検の回帰テスト）。

1. 利用者・サーバー由来の文字列を Embed に入れるビルダーは、Discord の上限
   （タイトル 256 / 説明 4096 / フィールド名 256 / フィールド値 1024 / フィールド 25 個 /
   全体 6000 / フッター 2048）に収まる。
2. 本文（`content=`）を送る箇所は `allowed_mentions` を明示する（誤メンション防止）。
   Embed 側はメンションを飛ばさないが、`content` は飛ぶため、ここだけは例外を作らない
   （やむを得ない例外は `_CONTENT_ALLOWLIST` に理由付きで書く）。
3. 利用者由来の表示名などを出す Cog の `_safe_text` 系ヘルパーは、メンションと
   マークダウンを崩す。
"""

from __future__ import annotations

import ast
import pathlib
from types import SimpleNamespace

import discord
import pytest

from cogs import afk as afk_cog
from cogs import announce as announce_cog
from cogs import backup as backup_cog
from cogs import giveaway as giveaway_cog
from cogs import info as info_cog
from cogs import levels as levels_cog
from cogs import logging as logging_cog
from cogs import polls as polls_cog
from cogs import rolepanel as rolepanel_cog
from cogs import starboard as starboard_cog
from cogs import sticky as sticky_cog
from cogs import tags as tags_cog
from cogs import verify as verify_cog
from cogs import welcome as welcome_cog
from services import announce as announce_service
from services import giveaway as giveaway_service
from services import polls as poll_service
from services import rolepanel as rolepanel_service
from services import verify as verify_service
from services import welcome as welcome_service

COGS_DIR = pathlib.Path(__file__).resolve().parent.parent / "cogs"

# `content=` を送るが `allowed_mentions` を付けていない箇所。
# メンションを含み得ない定型文（利用者入力・ID を含まない）だけをここに置く。
_CONTENT_ALLOWLIST: dict[tuple[str, str], str] = {
    ("reminders.py", "（このリマインダーは取り消されました）"): "メンションも利用者入力も含まない定型文",
}

LIMITS = {
    "title": 256,
    "description": 4096,
    "field_name": 256,
    "field_value": 1024,
    "fields": 25,
    "footer": 2048,
    "total": 6000,
}


def assert_embed_within_limits(embed: discord.Embed, *, label: str) -> None:
    """1 つの Embed が Discord の上限に収まっていることを確かめる。"""
    assert len(embed.title or "") <= LIMITS["title"], f"{label}: title"
    assert len(embed.description or "") <= LIMITS["description"], f"{label}: description"
    assert len(embed.fields) <= LIMITS["fields"], f"{label}: fields"
    total = len(embed.title or "") + len(embed.description or "")
    if embed.author and embed.author.name:
        assert len(embed.author.name) <= LIMITS["title"], f"{label}: author name"
        total += len(embed.author.name)
    if embed.footer and embed.footer.text:
        assert len(embed.footer.text) <= LIMITS["footer"], f"{label}: footer"
        total += len(embed.footer.text)
    for field in embed.fields:
        assert len(field.name) <= LIMITS["field_name"], f"{label}: field name {field.name[:20]!r}"
        assert len(field.value) <= LIMITS["field_value"], f"{label}: field value {field.name[:20]!r}"
        assert field.value.strip(), f"{label}: empty field value {field.name[:20]!r}"
        total += len(field.name) + len(field.value)
    assert total <= LIMITS["total"], f"{label}: total {total}"


def _guild(**kwargs):
    guild = SimpleNamespace(
        id=1,
        name="テストサーバー",
        description=None,
        member_count=10,
        roles=[],
        me=None,
        get_role=lambda role_id: None,
        get_channel=lambda channel_id: None,
        default_role=SimpleNamespace(permissions=SimpleNamespace(view_channel=True)),
    )
    for key, value in kwargs.items():
        setattr(guild, key, value)
    return guild


# --------------------------------------------------------------------------- #
# 1. Embed の上限（最大長の入力で作る）
# --------------------------------------------------------------------------- #
def test_poll_embed_with_max_options_and_many_voters():
    options = [
        poll_service.PollOption(id=option_id, label="あ" * poll_service.MAX_OPTION_LENGTH)
        for option_id in poll_service.OPTION_IDS
    ]
    poll = poll_service.Poll(
        message_id=1,
        guild_id=1,
        channel_id=2,
        author_id=3,
        title="タ" * poll_service.MAX_TITLE,
        options=options,
    )
    counts = {option.id: 1_000 for option in options}
    voters = {option.id: list(range(10**17, 10**17 + 60)) for option in options}
    embed = polls_cog.poll_embed(poll, counts, voters=voters, total=5_000)
    assert_embed_within_limits(embed, label="poll")


def test_rolepanel_embeds_with_max_roles_and_description():
    class _Role:
        position = 1
        managed = False
        permissions = SimpleNamespace(value=0)

        def __init__(self, role_id: int) -> None:
            self.id = role_id
            self.name = "r" * 100
            self.mention = f"<@&{role_id}>"

    panel = rolepanel_service.RolePanel(
        message_id=1,
        guild_id=1,
        channel_id=2,
        title="t" * rolepanel_service.MAX_TITLE,
        description="d" * rolepanel_service.MAX_DESCRIPTION,
        role_ids=[1_000 + index for index in range(rolepanel_service.MAX_ROLES)],
    )
    guild = _guild(get_role=_Role)
    assert_embed_within_limits(rolepanel_cog.panel_embed(panel, guild), label="rolepanel panel")
    assert_embed_within_limits(rolepanel_cog.edit_embed(panel, guild), label="rolepanel edit")


def test_welcome_embeds_with_max_message_length():
    settings = welcome_service.WelcomeSettings(
        guild_id=1,
        channel_id=2,
        join_message="j" * welcome_service.MAX_MESSAGE,
        leave_message="l" * welcome_service.MAX_MESSAGE,
        embed_title="t" * welcome_service.MAX_TITLE,
    )
    guild = _guild()
    assert_embed_within_limits(welcome_cog.settings_embed(settings, guild), label="welcome settings")
    assert_embed_within_limits(
        welcome_cog.welcome_embed(settings, guild, body="b" * welcome_service.MAX_MESSAGE, title="t" * 256),
        label="welcome message",
    )


def test_announce_embeds_with_max_lengths():
    announcement = announce_service.Announcement(
        id=1,
        guild_id=1,
        name="n" * announce_service.MAX_NAME,
        channel_id=2,
        schedule="daily 09:00",
        timezone="Asia/Tokyo",
        title="t" * announce_service.MAX_TITLE,
        content="c" * announce_service.MAX_CONTENT,
        enabled=True,
        next_run_at="2026-01-01T00:00:00+00:00",
        last_error="e" * 500,
        sent_count=10**6,
    )
    assert_embed_within_limits(announce_cog.announcement_embed(announcement), label="announce list")
    assert_embed_within_limits(announce_cog.deliver_embed(announcement), label="announce deliver")


def test_tags_embed_with_max_content():
    embed = tags_cog.tag_embed("n" * 32, "c" * 1800, uses=10**6)
    assert_embed_within_limits(embed, label="tag")


def test_giveaway_embed_with_max_winners():
    giveaway = giveaway_service.Giveaway(
        message_id=1,
        guild_id=1,
        channel_id=2,
        host_id=3,
        prize="p" * giveaway_service.MAX_PRIZE,
        winners=giveaway_service.MAX_WINNERS,
        ends_at="2026-01-01T00:00:00+00:00",
    )
    winners = list(range(10**17, 10**17 + giveaway_service.MAX_WINNERS))
    embed = giveaway_cog.giveaway_embed(giveaway, entries=10**6, winners=winners, guild=_guild())
    assert_embed_within_limits(embed, label="giveaway")


def test_verify_panel_with_max_lengths():
    settings = verify_service.VerifySettings(
        guild_id=1,
        verified_role_id=2,
        title="t" * verify_service.MAX_TITLE,
        description="d" * verify_service.MAX_DESCRIPTION,
    )
    assert_embed_within_limits(verify_cog.panel_embed(settings), label="verify panel")


def test_afk_and_backup_helpers_keep_long_values_short():
    from cogs.ui import field as ui_field

    embed = discord.Embed(title="AFK", description="x")
    ui_field(embed, "理由", afk_cog.display_reason("あ" * 5_000), inline=False)
    assert_embed_within_limits(embed, label="afk reason")
    # `_safe_text` はエスケープだけを行う（切り詰めは `field()` 側で行う）。
    assert backup_cog._safe_text("あ" * 5_000) == "あ" * 5_000


# --------------------------------------------------------------------------- #
# 2. 本文送信の allowed_mentions
# --------------------------------------------------------------------------- #
_SEND_ATTRS = {"send", "reply", "send_message", "edit", "respond"}


def _cog_files() -> list[pathlib.Path]:
    """`cogs/` 配下の全ファイル（パッケージ分割したサブモジュールを含む）。"""
    return sorted(
        path for path in COGS_DIR.rglob("*.py") if path.name != "__init__.py" and "__pycache__" not in path.parts
    )


def _content_calls_without_allowed_mentions(path: pathlib.Path) -> list[tuple[int, str]]:
    text = path.read_text(encoding="utf-8")
    tree = ast.parse(text)
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr in _SEND_ATTRS):
            continue
        keywords = {keyword.arg for keyword in node.keywords}
        if "allowed_mentions" in keywords:
            continue
        content = next((keyword for keyword in node.keywords if keyword.arg == "content"), None)
        if content is None or isinstance(content.value, ast.Constant) is False:
            # `content=` が定数以外（利用者入力など）なら必ず許可を明示する
            if content is not None:
                found.append((node.lineno, ast.get_source_segment(text, content.value) or ""))
            continue
        literal = str(content.value.value)
        if (path.name, literal) in _CONTENT_ALLOWLIST:
            continue
        found.append((node.lineno, literal))
    return found


@pytest.mark.parametrize("path", _cog_files(), ids=lambda path: path.name)
def test_content_sends_declare_allowed_mentions(path):
    offenders = _content_calls_without_allowed_mentions(path)
    assert offenders == [], f"{path.name}: allowed_mentions の無い本文送信: {offenders}"


# --------------------------------------------------------------------------- #
# 3. 利用者由来の文字列を無害化する
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "sanitize",
    [
        afk_cog.display_reason,
        backup_cog._safe_text,
        levels_cog._safe_text,
        logging_cog._safe_text,
        starboard_cog._safe_text,
        sticky_cog._safe_text,
        info_cog._safe_text,
    ],
)
def test_safe_text_neutralises_mentions_and_markdown(sanitize):
    raw = "@everyone @here <@123456789012345678> <@&123456789012345678> **太字** __下線__ `code`"
    text = sanitize(raw)
    assert "@everyone" not in text
    assert "@here" not in text
    assert "<@123456789012345678>" not in text
    assert "<@&123456789012345678>" not in text
    assert "**太字**" not in text
    assert "`code`" not in text


@pytest.mark.parametrize(
    "raw",
    [
        "[x](x) **a** [y](y)",  # 複数のリンク様の並び（escape_markdown が取りこぼす形）
        "**a**",
        "*i* _u_ ~s~ `c` |t| >q",
        "[click](https://example.com)",
    ],
)
def test_info_safe_text_escapes_every_markdown_character(raw):
    text = info_cog._safe_text(raw)
    # 未エスケープのマークダウン記号が 1 つも残らない
    for index, char in enumerate(text):
        if char in "*_~`|>[]":
            assert index > 0 and text[index - 1] == "\\", f"{raw!r} -> {text!r} ({char})"
    # 文字そのものは消えない（エスケープのみ）
    for char in set(raw) - {"*", "_", "~", "`", "|", ">", "[", "]"}:
        assert char in text


def test_info_safe_text_also_breaks_channel_links():
    """`/serverinfo` の説明などは本文ではないので、チャンネルリンクも有効にしない。

    （`starboard` などの転載本文は意図したチャンネルリンクを残すため、ここだけ別扱い。）
    """
    text = info_cog._safe_text("<#123456789012345678> を見てください")
    assert "<#123456789012345678>" not in text
    assert "を見てください" in text


def test_info_embeds_escape_other_peoples_names():
    """`/userinfo` `/serverinfo` は他人が付けられる名前・説明をそのまま出さない。"""
    member = SimpleNamespace(
        id=7,
        name="@everyone",
        display_name="**偽の案内**",
        bot=False,
        mention="<@7>",
        created_at=None,
        joined_at=None,
        display_avatar=SimpleNamespace(url="https://example.com/a.png"),
        roles=[],
    )
    guild = _guild(name="@here のサーバー", description="**太字** の説明")
    assert "@everyone" not in info_cog._safe_text(member.name)
    assert "@here" not in info_cog._safe_text(guild.name)
    assert "**" not in info_cog._safe_text(guild.description)
