"""チケットの事前フォーム（作成前の質問）と Web ダッシュボードからの返信のテスト。

- サービス層: 質問・回答の検証とクランプ、パネルの revision 楽観ロック、Web 返信設定と本文整形、
  回答の保存と Transcript への表示
- Cog: 質問があるパネルは Modal を出して作成を保留する / Modal 提出で回答を保存し
  `AllowedMentions.none()` で初回 Embed を送る / 保留なし・期限切れ・既存チケットは作成しない /
  Web 返信の送信直前検証（設定・状態・チャンネル・権限・レート制限）
- Web: 事前フォームの編集（クランプ・revision 楽観ロック・権限・CSRF・監査ログ）、
  Web 返信の opt-in（既定 OFF）・返信送信（Bot アクション・監査ログに本文を残さない・
  エラー文の XSS エスケープ・連続送信の制限）
- `main.web_action` の `ticket.web_reply` 分岐
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, unquote, urlparse

import discord
import pytest
from fastapi.testclient import TestClient

import main
from cogs.tickets import TicketFormModal, TicketPanelView
from cogs.tickets import forms as forms_module
from cogs.tickets.forms import ANSWER_CUSTOM_IDS, FORM_MODAL_ID
from services import bot_bridge, dashboard, guild_settings
from services import tickets as ticket_service
from services.database import Database
from services.revision import RevisionConflict
from web.app import create_app
from web.config import WebSettings

GUILD = 111
OTHER_GUILD = 222
PANEL_MESSAGE = 4242
PANEL_CHANNEL = 1000
TICKET_CHANNEL = 1400
LOG_CHANNEL = 1300
CREATOR = 5
STAFF = 7
BOT_ID = 999
MOD_LOG = 500
GENERAL = 501
SUPPORT_ROLE = 21

ADMINISTRATOR = 8
MANAGE_CHANNELS = 16
MANAGE_GUILD = 32
MANAGE_ROLES = 1 << 28


# --------------------------------------------------------------------------- #
# サービス層
# --------------------------------------------------------------------------- #
def test_form_question_validation_clamps_and_rejects():
    question = ticket_service.clean_form_question(
        {"label": "  どのような問題ですか？  ", "style": "paragraph", "required": False, "max_length": 99999}
    )
    assert question.label == "どのような問題ですか？"
    assert question.style == "paragraph"
    assert question.required is False
    assert question.max_length == ticket_service.FORM_MAX_LENGTH_LIMIT["paragraph"]
    short = ticket_service.clean_form_question({"label": "連絡先", "style": "short", "max_length": 0})
    assert short.max_length == 1
    default_short = ticket_service.clean_form_question({"label": "連絡先"})
    assert default_short.max_length == ticket_service.FORM_MAX_LENGTH_DEFAULT["short"]
    assert default_short.required is True
    with pytest.raises(ValueError):
        ticket_service.clean_form_question({"label": "   "})
    with pytest.raises(ValueError):
        ticket_service.clean_form_question({"label": "あ" * 46})
    with pytest.raises(ValueError):
        ticket_service.clean_form_question({"label": "質問", "style": "dropdown"})
    with pytest.raises(ValueError):
        ticket_service.clean_form_questions([{"label": f"質問{i}"} for i in range(6)])
    clipped = ticket_service.clean_form_question({"label": "質問", "placeholder": "あ" * 200})
    assert len(clipped.placeholder) == ticket_service.MAX_FORM_PLACEHOLDER


def test_form_answers_validate_required_clamp_and_strip_controls():
    questions = ticket_service.clean_form_questions(
        [
            {"label": "必須の質問", "style": "short", "required": True, "max_length": 5},
            {"label": "任意の質問", "style": "paragraph", "required": False, "max_length": 20},
        ]
    )
    answers = ticket_service.clean_form_answers(questions, ["  abcdefg\x00  ", " line1\r\nline2 "])
    assert answers[0].answer == "abcde"
    assert answers[1].answer == "line1\nline2"
    with pytest.raises(ValueError, match="必須の質問"):
        ticket_service.clean_form_answers(questions, ["   ", "x"])
    optional_blank = ticket_service.clean_form_answers(questions, ["ok", ""])
    assert optional_blank[1].answer == ""


def test_form_answer_fields_fit_within_embed_budget():
    answers = [ticket_service.TicketFormAnswer(label=f"質問{i}", answer="あ" * 4000) for i in range(5)]
    fields = ticket_service.form_answer_fields(answers)
    total = sum(len(name) + len(value) for name, value in fields)
    assert len(fields) == 5
    assert total <= ticket_service.FORM_ANSWER_TOTAL_LIMIT + 100
    assert all(len(name) <= 256 and len(value) <= 1024 for name, value in fields)
    # 質問文が長い場合は入り切らない分を省略し、案内のフィールドを入れる。
    long_labels = [ticket_service.TicketFormAnswer(label="質" * 250, answer="あ" * 1000) for _ in range(5)]
    clipped = ticket_service.form_answer_fields(long_labels)
    assert clipped[-1][0] == "ほか"
    assert sum(len(name) + len(value) for name, value in clipped) <= ticket_service.FORM_ANSWER_TOTAL_LIMIT + 100


async def test_panel_form_questions_and_revision_lock(db):
    panel = await ticket_service.create_panel(
        db,
        message_id=401,
        guild_id=1,
        channel_id=2,
        form_questions=[{"label": "質問1", "style": "short"}],
    )
    assert [q.label for q in panel.form_questions] == ["質問1"]
    assert panel.revision == 0
    updated = await ticket_service.update_panel(
        db, 401, guild_id=1, form_questions=[{"label": "質問2", "style": "paragraph"}], expect_revision=0
    )
    assert updated is not None
    assert updated.revision == 1
    assert [q.label for q in updated.form_questions] == ["質問2"]
    with pytest.raises(RevisionConflict):
        await ticket_service.update_panel(db, 401, guild_id=1, title="古い画面での保存", expect_revision=0)
    stored = await ticket_service.get_panel(db, 401)
    assert stored is not None and stored.title == ticket_service.DEFAULT_PANEL_TITLE


async def test_open_ticket_stores_form_answers_and_transcript_shows_them(db):
    answers = [
        ticket_service.TicketFormAnswer(label="お名前", answer="ゆうし"),
        ticket_service.TicketFormAnswer(label="内容", answer="ログイン\u200bできません"),
    ]
    ticket = await ticket_service.open_ticket(db, guild_id=1, channel_id=150, user_id=7, form_answers=answers)
    assert ticket is not None
    stored = await ticket_service.get_by_channel(db, 150)
    assert stored is not None
    assert [a.answer for a in stored.form_answers] == ["ゆうし", "ログイン\u200bできません"]
    text = ticket_service.build_transcript(stored, [])
    assert "## 事前フォームの回答" in text
    assert "### お名前" in text
    assert "> ゆうし" in text
    assert "> ログイン\u200bできません" in text
    # 回答が無いチケットには節を足さない。
    plain = await ticket_service.open_ticket(db, guild_id=1, channel_id=151, user_id=8)
    assert plain is not None
    assert "事前フォームの回答" not in ticket_service.build_transcript(plain, [])


async def test_list_open_tickets_orders_recent_activity_and_scopes_guild(db):
    first = await ticket_service.open_ticket(db, guild_id=1, channel_id=201, user_id=7)
    second = await ticket_service.open_ticket(db, guild_id=1, channel_id=202, user_id=8)
    other = await ticket_service.open_ticket(db, guild_id=2, channel_id=203, user_id=9)
    assert first is not None and second is not None and other is not None
    await db.write("UPDATE tickets SET last_activity_at = '2026-12-24T00:00:00+00:00' WHERE id = ?", (first.id,))
    await db.write("UPDATE tickets SET last_activity_at = '2026-12-25T00:00:00+00:00' WHERE id = ?", (second.id,))
    rows = await ticket_service.list_open_tickets(db, 1)
    assert [row.id for row in rows] == [second.id, first.id]
    await ticket_service.close_ticket(db, 202, 8)
    assert [row.id for row in await ticket_service.list_open_tickets(db, 1)] == [first.id]


async def test_web_reply_settings_default_off_revision_and_audit(db):
    default = await ticket_service.get_web_reply_settings(db, 1)
    assert default.enabled is False and default.revision == 0
    updated = await ticket_service.update_web_reply_settings(
        db,
        1,
        enabled=True,
        expect_revision=0,
        updated_by=7,
        audit={"actor": "tester", "action": "ticket.web_reply_settings", "actor_id": "7"},
    )
    assert updated.enabled is True and updated.revision == 1 and updated.updated_by == 7
    logs = await dashboard.list_logs(db, 1)
    assert logs and logs[0].action == "ticket.web_reply_settings"
    assert logs[0].detail["before"] == {"enabled": False}
    assert logs[0].detail["changes"] == {"enabled": True}
    with pytest.raises(RevisionConflict):
        await ticket_service.update_web_reply_settings(db, 1, enabled=False, expect_revision=0)


def test_web_reply_content_clamps_escapes_and_fits_discord_limit():
    with pytest.raises(ValueError):
        ticket_service.clean_web_reply_body(" \n\t ")
    body = ticket_service.clean_web_reply_body("あ" * 3000)
    assert len(body) == ticket_service.WEB_REPLY_MAX_LENGTH
    content = ticket_service.web_reply_content("**悪意*ある名前**<@123>", body)
    assert len(content) <= 2000
    assert "Web ダッシュボード" in content
    # 表示名の Markdown 記号はエスケープされる。
    assert "\\*\\*悪意" in content
    assert ticket_service.clean_staff_name("  ") == "スタッフ"
    assert len(ticket_service.clean_staff_name("a" * 200)) == ticket_service.WEB_REPLY_STAFF_NAME_LIMIT


# --------------------------------------------------------------------------- #
# Cog: 事前フォームの Modal
# --------------------------------------------------------------------------- #
class FakeRole:
    def __init__(
        self, role_id: int, name: str, *, position: int = 1, managed: bool = False, default: bool = False
    ) -> None:
        self.id = role_id
        self.name = name
        self.position = position
        self.managed = managed
        self._default = default
        self.mention = f"<@&{role_id}>"

    def is_default(self) -> bool:
        return self._default

    def __lt__(self, other: FakeRole) -> bool:
        return self.position < other.position


class FakeMember(discord.Member):
    def __init__(self, guild: FakeGuild, *, member_id: int = CREATOR, manage_channels: bool = False) -> None:
        self._user = SimpleNamespace(id=member_id, name="tester", bot=False)
        self._roles: list[int] = []
        self._state = None
        self.guild = guild
        self.nick = None
        self._manage_channels = manage_channels

    @property
    def guild_permissions(self) -> discord.Permissions:  # type: ignore[override]
        return discord.Permissions(manage_channels=self._manage_channels)

    def __str__(self) -> str:
        return f"テスター#{self._user.id}"

    def __hash__(self) -> int:
        return hash(self.id)


class FakeChannel(discord.TextChannel):
    def __init__(self, channel_id: int, name: str, guild: FakeGuild) -> None:
        self.id = channel_id
        self.name = name
        self.guild = guild
        self.category_id = None
        self.position = 0
        self.sent: list[dict[str, object]] = []
        self.send_error: Exception | None = None

    @property
    def type(self) -> discord.ChannelType:  # type: ignore[override]
        return discord.ChannelType.text

    @property
    def overwrites(self):  # type: ignore[override]
        return {}

    def permissions_for(self, target) -> discord.Permissions:  # type: ignore[override]
        return discord.Permissions(view_channel=True, send_messages=True, embed_links=True, read_message_history=True)

    async def send(self, **kwargs) -> SimpleNamespace:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(kwargs)
        return SimpleNamespace(id=len(self.sent))


class FakeGuild:
    def __init__(self) -> None:
        self.id = GUILD
        self.name = "テストサーバー"
        self.owner_id = 1
        self.owner = None
        self.roles = [
            FakeRole(GUILD, "@everyone", position=0, default=True),
            FakeRole(SUPPORT_ROLE, "サポート", position=10),
        ]
        self._roles = {role.id: role for role in self.roles}
        self.default_role = self.roles[0]
        self.channels: dict[int, object] = {}
        self.me = FakeMember(self, member_id=BOT_ID)
        self.created: list[dict[str, object]] = []

    def get_role(self, role_id: int):
        return self._roles.get(int(role_id))

    def get_channel(self, channel_id: int | None):
        return None if channel_id is None else self.channels.get(int(channel_id))

    def get_member(self, member_id: int):
        return None

    async def fetch_member(self, member_id: int):
        raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown member")

    async def fetch_channel(self, channel_id: int):
        channel = self.get_channel(channel_id)
        if channel is None:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown channel")
        return channel

    async def create_text_channel(self, name: str, **kwargs):
        channel = FakeChannel(9000 + len(self.created), name, self)
        self.created.append({"name": name, "channel": channel, **kwargs})
        self.channels[channel.id] = channel
        return channel


class FakeClient:
    def __init__(self, db, guild: FakeGuild | None = None, *, cog: object | None = None) -> None:
        self.db = db
        self.guild = guild
        self.user = SimpleNamespace(id=BOT_ID)
        # 本物の Cog と同じく `_pending_ticket_forms` を持つ状態の入れ物（拡張の再読み込みで
        # 分断されないよう、モジュール全体ではなく Cog のインスタンスが持つ作りに合わせる）。
        self._cog = cog if cog is not None else SimpleNamespace(_pending_ticket_forms={})

    def get_cog(self, name: str) -> object | None:
        return self._cog if name == "Tickets" else None

    async def fetch_channel(self, channel_id: int):
        channel = self.guild.get_channel(channel_id) if self.guild is not None else None
        if channel is None:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown channel")
        return channel


class _Response:
    """`interaction.response` の代わり。defer / send_message で応答済みになる。"""

    def __init__(self) -> None:
        self._done = False
        self.send_message = AsyncMock(side_effect=self._send_message)
        self.defer = AsyncMock(side_effect=self._defer)
        self.edit_message = AsyncMock()
        self.send_modal = AsyncMock()

    async def _send_message(self, **_kwargs) -> None:
        self._done = True

    async def _defer(self, **_kwargs) -> None:
        self._done = True

    def is_done(self) -> bool:
        return self._done


def _response() -> _Response:
    return _Response()


def _component_interaction(client, guild, user, *, message_id: int = PANEL_MESSAGE) -> SimpleNamespace:
    return SimpleNamespace(
        client=client,
        guild=guild,
        user=user,
        channel=guild.get_channel(PANEL_CHANNEL),
        message=SimpleNamespace(id=message_id, edit=AsyncMock()) if message_id is not None else None,
        response=_response(),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
        data={},
        type=discord.InteractionType.component,
    )


def _modal_components(values: list[str]) -> list[dict[str, object]]:
    return [
        {
            "type": 1,
            "components": [
                {"type": 4, "custom_id": custom_id, "value": value}
                for custom_id, value in zip(ANSWER_CUSTOM_IDS, values, strict=False)
            ],
        }
    ]


def _modal_interaction(client, guild, user, values: list[str]) -> SimpleNamespace:
    return SimpleNamespace(
        client=client,
        guild=guild,
        user=user,
        channel=None,
        message=None,
        response=_response(),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
        data={"custom_id": FORM_MODAL_ID, "components": _modal_components(values)},
        type=discord.InteractionType.modal_submit,
    )


def _embed_text(embed: discord.Embed) -> str:
    parts = [embed.title or "", embed.description or ""]
    parts.extend(f"{field.name}: {field.value}" for field in embed.fields)
    return "\n".join(parts)


def _followup_embed(interaction: SimpleNamespace) -> discord.Embed:
    assert interaction.followup.send.await_args is not None, "followup で返信していない"
    return interaction.followup.send.await_args.kwargs["embed"]


async def _make_form_panel(db, **kwargs):
    return await ticket_service.create_panel(
        db,
        message_id=PANEL_MESSAGE,
        guild_id=GUILD,
        channel_id=PANEL_CHANNEL,
        form_questions=[
            {"label": "どのような問題ですか？", "style": "paragraph", "required": True, "max_length": 1000},
            {"label": "連絡先（任意）", "style": "short", "required": False, "max_length": 100},
        ],
        **kwargs,
    )


async def test_pressing_create_on_a_form_panel_opens_the_modal(db):
    await _make_form_panel(db)
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members = [creator]
    interaction = _component_interaction(FakeClient(db, guild), guild, creator)

    await TicketPanelView().create_ticket(interaction)

    assert interaction.response.send_modal.await_count == 1
    modal = interaction.response.send_modal.await_args.args[0]
    assert isinstance(modal, TicketFormModal)
    assert modal.custom_id == FORM_MODAL_ID
    inputs = [item for item in modal.children if isinstance(item, discord.ui.TextInput)]
    assert [item.custom_id for item in inputs] == list(ANSWER_CUSTOM_IDS[:2])
    assert inputs[0].label == "どのような問題ですか？"
    assert inputs[0].style == discord.TextStyle.paragraph
    assert inputs[0].required is True
    assert inputs[0].max_length == 1000
    assert inputs[1].required is False
    assert inputs[1].max_length == 100
    # Modal を出すだけで、まだチケットは作らない。
    assert guild.created == []
    assert await ticket_service.get_open_by_user(db, GUILD, CREATOR) is None


async def test_opening_another_panel_while_a_form_is_pending_is_refused(db):
    """別のパネルの事前フォームに回答中に別のパネルを押しても、保留中のフォームを上書きしない。"""
    await _make_form_panel(db)
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members = [creator]
    client = FakeClient(db, guild)
    first = _component_interaction(client, guild, creator)
    await TicketPanelView().create_ticket(first)
    assert first.response.send_modal.await_count == 1

    other_channel = FakeChannel(PANEL_CHANNEL + 1, "チケット2", guild)
    guild.channels[other_channel.id] = other_channel
    other_panel = await ticket_service.create_panel(
        db,
        message_id=PANEL_MESSAGE + 1,
        guild_id=GUILD,
        channel_id=other_channel.id,
        form_questions=[{"label": "別のパネルの質問"}],
    )
    assert other_panel is not None
    second = SimpleNamespace(
        client=client,
        guild=guild,
        user=creator,
        channel=other_channel,
        message=SimpleNamespace(id=PANEL_MESSAGE + 1, edit=AsyncMock()),
        response=_response(),
        followup=SimpleNamespace(send=AsyncMock()),
        edit_original_response=AsyncMock(),
        data={},
        type=discord.InteractionType.component,
    )
    await TicketPanelView().create_ticket(second)

    assert second.response.send_modal.await_count == 0
    assert "事前フォームを開いています" in _embed_text(second.response.send_message.await_args.kwargs["embed"])
    # そのあと最初のフォームを提出すれば、最初のパネルの質問・チケットとして作られる。
    submit = _modal_interaction(client, guild, creator, ["最初の質問への回答", "連絡先"])
    from cogs.tickets.views import handle_form_interaction

    await handle_form_interaction(client.get_cog("Tickets"), submit)
    assert len(guild.created) == 1
    channel = guild.created[0]["channel"]
    text = _embed_text(channel.sent[0]["embed"])
    assert "どのような問題ですか？" in text
    assert "別のパネルの質問" not in text


async def test_form_modal_submit_creates_ticket_with_answers_and_no_other_mentions(db):
    await _make_form_panel(db)
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members = [creator]
    client = FakeClient(db, guild)
    press = _component_interaction(client, guild, creator)
    await TicketPanelView().create_ticket(press)

    submit = _modal_interaction(client, guild, creator, ["ログインできません <@123> @everyone", "discord@example.com"])
    handled = forms_module.extract_modal_value(submit.data["components"], ANSWER_CUSTOM_IDS[0])
    assert handled == "ログインできません <@123> @everyone"

    from cogs.tickets.views import handle_form_interaction

    assert await handle_form_interaction(client.get_cog("Tickets"), submit) is True

    # 先に defer してから followup で結果を返す（Modal の応答期限切れを防ぐ）。
    assert submit.response.defer.await_count == 1
    assert "チケットを作成しました" in _embed_text(_followup_embed(submit))
    assert len(guild.created) == 1
    channel = guild.created[0]["channel"]
    assert channel.sent, "初回 Embed が送られていない"
    sent = channel.sent[0]
    embed = sent["embed"]
    text = _embed_text(embed)
    assert "どのような問題ですか？" in text
    assert "ログインできません <@123> @everyone" in text
    assert "discord@example.com" in text
    assert sent["content"] == creator.mention
    # 作成者のメンションだけを許可し、回答に含まれる他のメンション・ロール・@everyone は飛ばさない。
    mentions = sent["allowed_mentions"]
    assert mentions.everyone is False and mentions.roles is False
    assert [member.id for member in mentions.users] == [CREATOR]
    stored = await ticket_service.get_open_by_user(db, GUILD, CREATOR)
    assert stored is not None
    assert [answer.answer for answer in stored.form_answers] == [
        "ログインできません <@123> @everyone",
        "discord@example.com",
    ]
    # 保留状態は 1 回で消費される（二重送信で 2 件作らない）。
    again = _modal_interaction(client, guild, creator, ["x", "y"])
    assert await handle_form_interaction(client.get_cog("Tickets"), again) is True
    assert again.followup.send.await_count == 1
    assert "有効期限" in _embed_text(_followup_embed(again))
    assert len(guild.created) == 1


async def test_form_modal_submit_without_pending_state_fails_closed(db):
    await _make_form_panel(db)
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members = [creator]
    client = FakeClient(db, guild)
    submit = _modal_interaction(client, guild, creator, ["回答", "連絡先"])

    from cogs.tickets.views import handle_form_interaction

    await handle_form_interaction(client.get_cog("Tickets"), submit)

    assert guild.created == []
    assert "有効期限" in _embed_text(_followup_embed(submit))


async def test_expired_pending_form_is_rejected(db):
    await _make_form_panel(db)
    store: dict = {}
    forms_module.remember_pending_form(
        store,
        guild_id=GUILD,
        user_id=CREATOR,
        message_id=PANEL_MESSAGE,
        channel_id=PANEL_CHANNEL,
        questions=[ticket_service.TicketFormQuestion(label="質問")],
        now=100.0,
    )
    assert store
    assert (
        forms_module.take_pending_form(store, GUILD, CREATOR, now=100.0 + forms_module.PENDING_FORM_TTL_SECONDS + 1)
        is None
    )


async def test_modal_submit_blocks_when_user_already_has_an_open_ticket(db):
    await _make_form_panel(db)
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members = [creator]
    client = FakeClient(db, guild)
    press = _component_interaction(client, guild, creator)
    await TicketPanelView().create_ticket(press)
    # フォームを開いている間に別のチケットが開いた。
    existing_channel = FakeChannel(1500, "ticket-0001-tester", guild)
    guild.channels[1500] = existing_channel
    await ticket_service.open_ticket(db, guild_id=GUILD, channel_id=1500, user_id=CREATOR)
    submit = _modal_interaction(client, guild, creator, ["回答", ""])

    from cogs.tickets.views import handle_form_interaction

    await handle_form_interaction(client.get_cog("Tickets"), submit)

    assert guild.created == []
    assert "すでにチケットがあります" in _embed_text(_followup_embed(submit))


async def test_modal_submit_validates_required_answers_server_side(db):
    await _make_form_panel(db)
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members = [creator]
    client = FakeClient(db, guild)
    press = _component_interaction(client, guild, creator)
    await TicketPanelView().create_ticket(press)
    submit = _modal_interaction(client, guild, creator, ["   ", "x"])

    from cogs.tickets.views import handle_form_interaction

    await handle_form_interaction(client.get_cog("Tickets"), submit)

    assert guild.created == []
    assert "必須" in _embed_text(_followup_embed(submit))


async def test_form_modal_submit_reports_error_and_restores_pending_after_unexpected_error(db, monkeypatch):
    """defer 後の想定外の例外でも応答を返し、未作成なら保留を戻して再提出できる。"""
    await _make_form_panel(db)
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members = [creator]
    client = FakeClient(db, guild)
    press = _component_interaction(client, guild, creator)
    await TicketPanelView().create_ticket(press)

    original_get_panel = ticket_service.get_panel
    calls = {"count": 0}

    async def broken_get_panel(database, message_id):
        calls["count"] += 1
        raise RuntimeError("db down")

    monkeypatch.setattr(ticket_service, "get_panel", broken_get_panel)
    submit = _modal_interaction(client, guild, creator, ["回答", "連絡先"])

    from cogs.tickets.views import handle_form_interaction

    await handle_form_interaction(client.get_cog("Tickets"), submit)

    assert calls["count"] == 1
    assert guild.created == []
    assert submit.response.defer.await_count == 1
    assert "処理に失敗しました" in _embed_text(_followup_embed(submit))
    # 保留が戻っているので、パネルを開き直さずにもう一度提出できる。
    monkeypatch.setattr(ticket_service, "get_panel", original_get_panel)
    retry = _modal_interaction(client, guild, creator, ["回答", "連絡先"])
    await handle_form_interaction(client.get_cog("Tickets"), retry)
    assert len(guild.created) == 1
    assert "チケットを作成しました" in _embed_text(_followup_embed(retry))


async def test_form_modal_submit_does_not_restore_pending_after_ticket_created(db, monkeypatch):
    """チケット作成後の例外では保留を戻さない（二重作成を許さない）。"""
    await _make_form_panel(db)
    guild = FakeGuild()
    creator = FakeMember(guild)
    guild.members = [creator]
    client = FakeClient(db, guild)
    press = _component_interaction(client, guild, creator)
    await TicketPanelView().create_ticket(press)

    from cogs.tickets import views as views_module

    async def create_then_fail(interaction, *, panel=None, answers=None):
        channel = await interaction.guild.create_text_channel("ticket-9999-tester")
        await ticket_service.open_ticket(
            db, guild_id=GUILD, channel_id=channel.id, user_id=CREATOR, form_answers=answers
        )
        raise RuntimeError("after create")

    monkeypatch.setattr(views_module, "create_ticket_after_checks", create_then_fail)
    submit = _modal_interaction(client, guild, creator, ["回答", "連絡先"])
    await views_module.handle_form_interaction(client.get_cog("Tickets"), submit)
    assert "処理に失敗しました" in _embed_text(_followup_embed(submit))
    store = client.get_cog("Tickets")._pending_ticket_forms
    assert (GUILD, CREATOR) not in store
    again = _modal_interaction(client, guild, creator, ["回答", "連絡先"])
    await views_module.handle_form_interaction(client.get_cog("Tickets"), again)
    assert len(guild.created) == 1
    assert "有効期限" in _embed_text(_followup_embed(again))


# --------------------------------------------------------------------------- #
# Cog: Web ダッシュボードからの返信
# --------------------------------------------------------------------------- #
async def _seed_reply_world(
    bot,
    db,
    *,
    enabled: bool = True,
    send_messages: bool = True,
    actor_view: bool = True,
    extra_member_ids: tuple[int, ...] = (),
):
    guild = FakeGuild()
    channel = FakeChannel(TICKET_CHANNEL, "ticket-0001-creator", guild)
    guild.channels[TICKET_CHANNEL] = channel
    staff = FakeMember(guild, member_id=STAFF)
    extra = [FakeMember(guild, member_id=member_id) for member_id in extra_member_ids]
    guild.members = [staff, *extra]

    def get_member(member_id):
        return next((member for member in guild.members if member.id == int(member_id)), None)

    async def fetch_member(member_id):
        member = get_member(member_id)
        if member is None:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown member")
        return member

    guild.get_member = get_member  # type: ignore[method-assign]
    guild.fetch_member = fetch_member  # type: ignore[method-assign]

    def permissions_for(target) -> discord.Permissions:
        if target is guild.me:
            return discord.Permissions(view_channel=True, send_messages=send_messages)
        return discord.Permissions(view_channel=actor_view, send_messages=True)

    channel.permissions_for = permissions_for  # type: ignore[method-assign]
    ticket = await ticket_service.open_ticket(db, guild_id=GUILD, channel_id=TICKET_CHANNEL, user_id=CREATOR)
    assert ticket is not None
    await ticket_service.update_web_reply_settings(db, GUILD, enabled=enabled)
    bot.get_guild = lambda guild_id: guild if int(guild_id) == GUILD else None
    return SimpleNamespace(guild=guild, channel=channel, ticket=ticket)


async def test_web_reply_sends_with_allowed_mentions_none_and_updates_activity(bot, db):
    world = await _seed_reply_world(bot, db)
    cog = bot.get_cog("Tickets")
    await db.write(
        "UPDATE tickets SET last_activity_at = '2026-12-24T00:00:00+00:00', autoclose_warned_at = '2026-12-24T01:00:00+00:00' WHERE id = ?",
        (world.ticket.id,),
    )

    result = await cog.web_reply(
        GUILD,
        world.ticket.id,
        body="こんにちは <@123> @everyone **太字**",
        actor_id=STAFF,
        actor_name="スタッフA",
    )

    assert result["ok"] is True
    assert result["ticket_id"] == world.ticket.id
    assert result["channel_id"] == TICKET_CHANNEL
    assert result["message_id"] == 1
    assert result["length"] == len("こんにちは <@123> @everyone **太字**")
    assert len(world.channel.sent) == 1
    sent = world.channel.sent[0]
    assert "スタッフA" in sent["content"]
    assert "Web ダッシュボード" in sent["content"]
    assert "こんにちは <@123> @everyone **太字**" in sent["content"]
    mentions = sent["allowed_mentions"]
    assert mentions.everyone is False and mentions.roles is False and mentions.users is False
    stored = await ticket_service.get_by_channel(db, TICKET_CHANNEL)
    assert stored is not None
    assert stored.last_activity_at != "2026-12-24T00:00:00+00:00"
    assert stored.autoclose_warned_at is None


async def test_web_reply_personal_and_actor_access_fail_closed(bot, db):
    """実行者が見られないチケットチャンネルには書き込まない（Bot の権限では代用しない）。"""
    world = await _seed_reply_world(bot, db, actor_view=False)
    cog = bot.get_cog("Tickets")
    result = await cog.web_reply(GUILD, world.ticket.id, body="hello", actor_id=STAFF, actor_name="A")
    assert result["ok"] is False
    assert "見る権限" in result["reason"]
    assert world.channel.sent == []

    # 閲覧権限があっても、サーバーにいない・ID が不正な実行者は返信できない。
    world.channel.permissions_for = lambda target: discord.Permissions(  # type: ignore[method-assign]
        view_channel=True, send_messages=True
    )
    missing_actor = await cog.web_reply(GUILD, world.ticket.id, body="hello", actor_id=12345, actor_name="A")
    assert missing_actor["ok"] is False
    assert "メンバーを確認できませんでした" in missing_actor["reason"]
    assert world.channel.sent == []

    non_member = await cog.web_reply(GUILD, world.ticket.id, body="hello", actor_id="not-a-number", actor_name="A")
    assert non_member["ok"] is False
    assert world.channel.sent == []


async def test_web_reply_rechecks_settings_right_before_send(bot, db):
    """チャンネル取得の途中で Web 返信が OFF にされたら送らない。"""
    world = await _seed_reply_world(bot, db)
    cog = bot.get_cog("Tickets")
    original_fetch = world.guild.fetch_channel

    async def fetch_and_disable(channel_id):
        await ticket_service.update_web_reply_settings(db, GUILD, enabled=False)
        return await original_fetch(channel_id)

    world.guild.fetch_channel = fetch_and_disable

    result = await cog.web_reply(GUILD, world.ticket.id, body="hello", actor_id=STAFF, actor_name="A")

    assert result["ok"] is False
    assert "無効" in result["reason"]
    assert world.channel.sent == []


async def test_actor_visible_channels_filters_by_discord_permission(bot, db):
    guild = FakeGuild()
    allowed = FakeChannel(1601, "ticket-1", guild)
    hidden = FakeChannel(1602, "ticket-2", guild)
    guild.channels[1601] = allowed
    guild.channels[1602] = hidden
    staff = FakeMember(guild, member_id=STAFF)
    guild.members = [staff]
    guild.get_member = lambda member_id: staff if int(member_id) == STAFF else None  # type: ignore[method-assign]

    async def fetch_member(member_id):
        if int(member_id) == STAFF:
            return staff
        raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown")

    guild.fetch_member = fetch_member  # type: ignore[method-assign]
    allowed.permissions_for = lambda _target: discord.Permissions(view_channel=True)  # type: ignore[method-assign]
    hidden.permissions_for = lambda _target: discord.Permissions(view_channel=False)  # type: ignore[method-assign]
    bot.get_guild = lambda guild_id: guild if int(guild_id) == GUILD else None
    cog = bot.get_cog("Tickets")

    result = await cog.actor_visible_channels(GUILD, STAFF, [1601, 1602, 1603])
    assert result == {"ok": True, "visible": [1601]}

    unknown = await cog.actor_visible_channels(GUILD, 12345, [1601])
    assert unknown["ok"] is False and unknown["visible"] == []

    missing_guild = await cog.actor_visible_channels(OTHER_GUILD, STAFF, [1601])
    assert missing_guild["ok"] is False and missing_guild["visible"] == []


async def test_web_reply_is_disabled_by_default(bot, db):
    world = await _seed_reply_world(bot, db, enabled=False)
    cog = bot.get_cog("Tickets")

    result = await cog.web_reply(GUILD, world.ticket.id, body="hello", actor_id=STAFF, actor_name="A")

    assert result["ok"] is False
    assert "無効" in result["reason"]
    assert world.channel.sent == []


@pytest.mark.parametrize(
    ("setup_error", "expected"),
    [
        ("not_found", "見つかりません"),
        ("forbidden", "確認できません"),
    ],
)
async def test_web_reply_rechecks_channel_and_fails_closed(bot, db, setup_error, expected):
    world = await _seed_reply_world(bot, db)
    cog = bot.get_cog("Tickets")

    async def fetch(channel_id):
        if setup_error == "not_found":
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown")
        raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "forbidden")

    world.guild.fetch_channel = fetch

    result = await cog.web_reply(GUILD, world.ticket.id, body="hello", actor_id=STAFF, actor_name="A")

    assert result["ok"] is False
    assert expected in result["reason"]
    assert world.channel.sent == []


async def test_web_reply_requires_bot_send_permission_and_open_ticket(bot, db):
    world = await _seed_reply_world(bot, db, send_messages=False)
    cog = bot.get_cog("Tickets")
    result = await cog.web_reply(GUILD, world.ticket.id, body="hello", actor_id=STAFF, actor_name="A")
    assert result["ok"] is False
    assert "権限" in result["reason"]
    assert world.channel.sent == []

    world.channel.permissions_for = lambda _member: discord.Permissions(view_channel=True, send_messages=True)
    await ticket_service.close_ticket(db, TICKET_CHANNEL, STAFF)
    closed = await cog.web_reply(GUILD, world.ticket.id, body="hello", actor_id=STAFF, actor_name="A")
    assert closed["ok"] is False
    assert "閉じています" in closed["reason"]

    # 別ギルドのチケットは触れない。
    other = await ticket_service.open_ticket(db, guild_id=OTHER_GUILD, channel_id=1555, user_id=8)
    assert other is not None
    missing = await cog.web_reply(GUILD, other.id, body="hello", actor_id=STAFF, actor_name="A")
    assert missing["ok"] is False
    assert "見つかりません" in missing["reason"]


async def test_web_reply_rate_limits_consecutive_sends(bot, db):
    world = await _seed_reply_world(bot, db, extra_member_ids=(501, 502))
    cog = bot.get_cog("Tickets")
    sender = 501
    other_sender = 502

    first = await cog.web_reply(GUILD, world.ticket.id, body="1", actor_id=sender, actor_name="A", now=100.0)
    assert first["ok"] is True
    too_soon = await cog.web_reply(GUILD, world.ticket.id, body="2", actor_id=sender, actor_name="A", now=101.0)
    assert too_soon["ok"] is False
    assert "返信が続いています" in too_soon["reason"]
    # 3 秒以上あけて 5 件までは送れるが、1 分に 6 件目は止まる。
    stamp = 103.0
    for index in range(4):
        ok = await cog.web_reply(GUILD, world.ticket.id, body=f"{index}", actor_id=sender, actor_name="A", now=stamp)
        assert ok["ok"] is True
        stamp += 3.1
    blocked = await cog.web_reply(GUILD, world.ticket.id, body="overflow", actor_id=sender, actor_name="A", now=stamp)
    assert blocked["ok"] is False
    assert "短時間" in blocked["reason"]
    # 別のスタッフは制限されない。
    other_staff = await cog.web_reply(
        GUILD, world.ticket.id, body="ok", actor_id=other_sender, actor_name="B", now=stamp
    )
    assert other_staff["ok"] is True


async def test_web_reply_rejects_empty_body(bot, db):
    world = await _seed_reply_world(bot, db)
    cog = bot.get_cog("Tickets")
    result = await cog.web_reply(GUILD, world.ticket.id, body="   ", actor_id=STAFF, actor_name="A")
    assert result["ok"] is False
    assert "返信内容を入力してください" in result["reason"]
    assert world.channel.sent == []


async def test_web_reply_reports_activity_update_failure_after_retry(bot, db, monkeypatch):
    world = await _seed_reply_world(bot, db)
    cog = bot.get_cog("Tickets")
    original = ticket_service.touch_activity
    calls = {"count": 0}

    async def flaky_touch(database, channel_id, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("db locked")
        return await original(database, channel_id, **kwargs)

    monkeypatch.setattr(ticket_service, "touch_activity", flaky_touch)
    retried = await cog.web_reply(GUILD, world.ticket.id, body="hello", actor_id=STAFF, actor_name="A", now=100.0)
    assert retried["ok"] is True
    assert retried["activity_updated"] is True
    assert "warning" not in retried
    assert calls["count"] == 2

    async def broken_touch(database, channel_id, **kwargs):
        calls["count"] += 1
        raise RuntimeError("db locked")

    calls["count"] = 0
    monkeypatch.setattr(ticket_service, "touch_activity", broken_touch)
    failed = await cog.web_reply(GUILD, world.ticket.id, body="hello2", actor_id=STAFF, actor_name="A", now=200.0)
    assert failed["ok"] is True
    assert failed["activity_updated"] is False
    assert "最終活動時刻" in failed["warning"]
    assert calls["count"] == 2
    assert len(world.channel.sent) == 2


async def test_web_reply_distinguishes_cache_miss_from_not_joined(bot, db):
    world = await _seed_reply_world(bot, db)
    cog = bot.get_cog("Tickets")
    bot.get_guild = lambda guild_id: None  # type: ignore[method-assign]

    async def not_joined(guild_id):
        raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "unknown guild")

    bot.fetch_guild = not_joined  # type: ignore[method-assign]
    missing = await cog.web_reply(GUILD, world.ticket.id, body="hello", actor_id=STAFF, actor_name="A")
    assert missing["ok"] is False
    assert "参加していません" in missing["reason"]

    async def forbidden(guild_id):
        raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no")

    bot.fetch_guild = forbidden  # type: ignore[method-assign]
    denied = await cog.web_reply(GUILD, world.ticket.id, body="hello", actor_id=STAFF, actor_name="A", now=100.0)
    assert denied["ok"] is False
    assert "確認できませんでした" in denied["reason"]

    async def api_error(guild_id):
        raise discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom")

    bot.fetch_guild = api_error  # type: ignore[method-assign]
    broken = await cog.web_reply(GUILD, world.ticket.id, body="hello", actor_id=STAFF, actor_name="A", now=200.0)
    assert broken["ok"] is False
    assert "時間をおいて" in broken["reason"]
    assert world.channel.sent == []

    # キャッシュミスでも fetch_guild で参加を確認できたら、取得したギルドで続けて返信する。
    async def joined(guild_id):
        return world.guild

    bot.fetch_guild = joined  # type: ignore[method-assign]
    sent = await cog.web_reply(GUILD, world.ticket.id, body="hello", actor_id=STAFF, actor_name="A", now=300.0)
    assert sent["ok"] is True
    assert len(world.channel.sent) == 1
    assert "hello" in world.channel.sent[0]["content"]


async def test_web_reply_resolves_bot_member_when_fetched_guild_has_no_cache(bot, db):
    """fetch_guild で取得したギルド（メンバーキャッシュが空）でも Bot 自身を取り直して返信する。"""
    world = await _seed_reply_world(bot, db)
    cog = bot.get_cog("Tickets")
    world.guild.me = None
    world.guild.members.append(FakeMember(world.guild, member_id=BOT_ID))
    bot._connection.user = SimpleNamespace(id=BOT_ID)  # type: ignore[assignment]
    bot.get_guild = lambda guild_id: None  # type: ignore[method-assign]

    async def joined(guild_id):
        return world.guild

    bot.fetch_guild = joined  # type: ignore[method-assign]
    result = await cog.web_reply(GUILD, world.ticket.id, body="hello", actor_id=STAFF, actor_name="A")
    assert result["ok"] is True
    assert len(world.channel.sent) == 1


async def test_main_web_action_dispatches_ticket_web_reply():
    calls: list[dict[str, object]] = []

    class StubCog:
        async def web_reply(self, guild_id, ticket_id, **kwargs):
            calls.append({"guild_id": guild_id, "ticket_id": ticket_id, **kwargs})
            return {"ok": True, "message_id": 12}

        async def actor_visible_channels(self, guild_id, actor_id, channel_ids):
            calls.append({"visible_guild": guild_id, "actor_id": actor_id, "channel_ids": channel_ids})
            return {"ok": True, "visible": [1400]}

    bot = SimpleNamespace(get_cog=lambda name: StubCog() if name == "Tickets" else None)
    result = await main.web_action(
        bot,
        "ticket.web_reply",
        {"guild_id": 111, "ticket_id": 5, "body": "hi", "actor_id": "7", "actor_name": "tester"},
    )
    assert result == {"ok": True, "message_id": 12}
    visible = await main.web_action(
        bot, "ticket.visible_channels", {"guild_id": 111, "actor_id": "7", "channel_ids": [1400, 1401]}
    )
    assert visible == {"ok": True, "visible": [1400]}
    assert calls == [
        {"guild_id": 111, "ticket_id": 5, "body": "hi", "actor_id": "7", "actor_name": "tester"},
        {"visible_guild": 111, "actor_id": "7", "channel_ids": [1400, 1401]},
    ]
    missing = await main.web_action(SimpleNamespace(get_cog=lambda _name: None), "ticket.web_reply", {"guild_id": 111})
    assert missing["ok"] is False
    assert "読み込まれていません" in missing["reason"]
    missing_visible = await main.web_action(
        SimpleNamespace(get_cog=lambda _name: None), "ticket.visible_channels", {"guild_id": 111}
    )
    assert missing_visible["ok"] is False and missing_visible["visible"] == []


# --------------------------------------------------------------------------- #
# Web ダッシュボード
# --------------------------------------------------------------------------- #
def _role(
    role_id: int, name: str, *, position: int = 5, permissions: int = 0, managed: bool = False, is_default: bool = False
) -> dict:
    return {
        "id": role_id,
        "name": name,
        "position": position,
        "permissions": permissions,
        "managed": managed,
        "is_default": is_default,
        "channel_overwrites": {},
    }


def _snapshot() -> dict:
    return {
        "ready": True,
        "guilds": [
            {
                "id": str(GUILD),
                "name": "テストサーバー",
                "member_count": 3,
                "bot_top_role_position": 50,
                "bot_permissions": MANAGE_ROLES,
                "channels": [
                    {"id": MOD_LOG, "name": "mod-log", "type": "text", "private": True},
                    {"id": GENERAL, "name": "general", "type": "text", "private": False},
                    {"id": TICKET_CHANNEL, "name": "ticket-0001-creator", "type": "text", "private": True},
                ],
                "roles": [
                    _role(400, "@everyone", position=0, is_default=True),
                    _role(10, "色ロール"),
                    _role(15, "モデレーター", position=20, permissions=1 << 13),
                ],
            }
        ],
        "latency_ms": 5,
    }


def _seed(path: Path) -> None:
    async def run() -> None:
        database = Database(path)
        await database.connect()
        try:
            await guild_settings.update_settings(database, GUILD, preset="standard")
            await ticket_service.create_panel(
                database,
                message_id=8001,
                guild_id=GUILD,
                channel_id=GENERAL,
                support_role_ids=[10],
            )
            await ticket_service.create_panel(
                database,
                message_id=8002,
                guild_id=OTHER_GUILD,
                channel_id=GENERAL,
                support_role_ids=[10],
            )
            await ticket_service.open_ticket(database, guild_id=GUILD, channel_id=TICKET_CHANNEL, user_id=CREATOR)
        finally:
            await database.close()

    asyncio.run(run())


async def _read(path: Path, reader):
    database = Database(path)
    await database.connect()
    try:
        return await reader(database)
    finally:
        await database.close()


def _ticket_panel(path: Path, message_id: int = 8001):
    return asyncio.run(_read(path, lambda database: ticket_service.get_panel(database, message_id)))


def _web_reply_settings(path: Path, guild_id: int = GUILD):
    return asyncio.run(_read(path, lambda database: ticket_service.get_web_reply_settings(database, guild_id)))


def _audit(path: Path, guild_id: int = GUILD) -> list[dashboard.AuditLog]:
    return asyncio.run(_read(path, lambda database: dashboard.list_logs(database, guild_id, limit=50)))


class _OAuth:
    def __init__(self, permissions: int = ADMINISTRATOR) -> None:
        self.permissions = permissions
        self.revoked = False

    def authorize_url(self, state: str) -> str:
        return f"https://discord.com/oauth2/authorize?client_id=test&state={state}"

    async def exchange_code(self, code: str) -> str:
        return "access-token"

    async def fetch_user(self, token: str) -> dict:
        return {"id": "1", "username": "tester", "global_name": "テスター", "avatar": None}

    async def fetch_guilds(self, token: str) -> list[dict]:
        if self.revoked:
            return []
        return [
            {
                "id": str(GUILD),
                "name": "テストサーバー",
                "permissions": str(self.permissions),
                "icon": None,
                "owner": False,
            }
        ]


def _web_settings(tmp_path: Path) -> WebSettings:
    return WebSettings(
        db_path=tmp_path / "web.db",
        client_id="client-id",
        client_secret="client-secret",
        redirect_uri="http://testserver/auth/callback",
        session_secret="test-session-secret",
        dev_token="",
    )


def _loc(response) -> str:
    return unquote(response.headers.get("location", ""))


def _login(client: TestClient) -> dict:
    response = client.get("/auth/login", follow_redirects=False)
    assert response.status_code == 302, response.text
    state = parse_qs(urlparse(_loc(response)).query)["state"][0]
    callback = client.get(f"/auth/callback?code=abc&state={state}", follow_redirects=False)
    assert callback.status_code == 302, callback.text
    return client.get("/api/me").json()


@pytest.fixture
def web(tmp_path):
    _seed(tmp_path / "web.db")
    bot_bridge.set_snapshot(_snapshot())
    bot_bridge.set_action_runner(None)

    def make(permissions: int = ADMINISTRATOR) -> TestClient:
        oauth = _OAuth(permissions)
        app = create_app(settings=_web_settings(tmp_path), oauth_client=oauth)
        client = TestClient(app)
        client.oauth = oauth  # type: ignore[attr-defined]
        return client

    try:
        yield make, tmp_path
    finally:
        bot_bridge.set_snapshot({"ready": False, "guilds": [], "latency_ms": None})
        bot_bridge.set_action_runner(None)


def test_tickets_page_shows_form_editor_and_web_reply_default_off(web):
    make, _tmp = web
    client = make()
    with client:
        _login(client)
        page = client.get(f"/guilds/{GUILD}/tickets")
        assert page.status_code == 200
        assert "事前フォーム" in page.text
        assert 'name="form_label_1"' in page.text
        assert "Web からの返信" in page.text
        assert "無効（既定 OFF）" in page.text
        assert "対応中のチケット（1 件）" in page.text
        assert "チケット #1" in page.text
        assert "#ticket-0001-creator" in page.text
        # 既定 OFF では返信フォームを出さない。
        assert f"/guilds/{GUILD}/tickets/1/reply" not in page.text


def test_ticket_form_save_clamps_and_audits(web):
    make, tmp_path = web
    path = tmp_path / "web.db"
    client = make()
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/tickets/8001/form",
            data={
                "csrf": me["csrf"],
                "revision": "0",
                "form_label_1": "どのような問題ですか？",
                "form_style_1": "paragraph",
                "form_required_1": "1",
                "form_max_length_1": "9999",
                "form_placeholder_1": "例: ログインできない",
                "form_label_2": "連絡先（任意）",
                "form_style_2": "short",
                "form_max_length_2": "0",
                "form_label_3": "",
            },
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "saved=form" in _loc(response)
    panel = _ticket_panel(path)
    assert panel.revision == 1
    assert [q.label for q in panel.form_questions] == ["どのような問題ですか？", "連絡先（任意）"]
    first, second = panel.form_questions
    assert first.style == "paragraph" and first.required is True
    assert first.max_length == ticket_service.FORM_MAX_LENGTH_LIMIT["paragraph"]
    assert first.placeholder == "例: ログインできない"
    assert second.style == "short" and second.required is False
    assert second.max_length == 1
    logs = [log for log in _audit(path) if log.action == "ticket.form"]
    assert logs
    assert logs[0].detail["question_count"] == 2
    assert logs[0].detail["before"] == {"question_count": 0}
    # 別ギルドのパネルは変わらない。
    assert _ticket_panel(path, 8002).form_questions == []
    # 質問があるパネルはページに一覧と質問欄が出る。
    with client:
        page = client.get(f"/guilds/{GUILD}/tickets")
        assert "どのような問題ですか？" in page.text
        assert "事前フォーム（2 / 5 問" in page.text


def test_ticket_form_save_requires_valid_revision_and_handles_conflict(web):
    make, tmp_path = web
    path = tmp_path / "web.db"

    async def bump() -> None:
        database = Database(path)
        await database.connect()
        try:
            await ticket_service.update_panel(database, 8001, guild_id=GUILD, title="他の人の変更")
        finally:
            await database.close()

    asyncio.run(bump())
    client = make()
    with client:
        me = _login(client)
        missing = client.post(
            f"/guilds/{GUILD}/tickets/8001/form",
            data={"csrf": me["csrf"], "form_label_1": "質問"},
            follow_redirects=False,
        )
        assert "error=" in _loc(missing)
        conflict = client.post(
            f"/guilds/{GUILD}/tickets/8001/form",
            data={"csrf": me["csrf"], "revision": "0", "form_label_1": "自分の質問"},
            follow_redirects=False,
        )
        assert conflict.status_code == 409
        assert "他の操作でチケットパネルが変更されました" in conflict.text
        invalid = client.post(
            f"/guilds/{GUILD}/tickets/8001/form",
            data={"csrf": me["csrf"], "revision": "1", "form_label_1": "質問", "form_style_1": "weird"},
            follow_redirects=False,
        )
        assert invalid.status_code == 400
        assert "short（短文）か paragraph（長文）" in invalid.text
        # 入力保持: 送信した質問文と最新の revision がフォームに残る。
        assert 'name="form_label_1" value="質問"' in invalid.text
        assert 'name="revision" value="1"' in invalid.text
    assert _ticket_panel(path).form_questions == []


def test_ticket_form_save_requires_csrf_manage_channels_and_rechecks(web):
    make, tmp_path = web
    path = tmp_path / "web.db"

    denied_client = make(permissions=MANAGE_GUILD | MANAGE_ROLES)
    with denied_client:
        me = _login(denied_client)
        denied = denied_client.post(
            f"/guilds/{GUILD}/tickets/8001/form",
            data={"csrf": me["csrf"], "revision": "0", "form_label_1": "質問"},
            follow_redirects=False,
        )
        assert "error=" in _loc(denied)
        assert "チャンネルを管理" in _loc(denied)
    assert _ticket_panel(path).form_questions == []

    client = make()
    with client:
        _login(client)
        no_csrf = client.post(
            f"/guilds/{GUILD}/tickets/8001/form",
            data={"revision": "0", "form_label_1": "質問"},
        )
        assert no_csrf.status_code == 403
        me = client.get("/api/me").json()
        assert client.get(f"/guilds/{GUILD}/tickets").status_code == 200
        client.oauth.revoked = True  # type: ignore[attr-defined]
        revoked = client.post(
            f"/guilds/{GUILD}/tickets/8001/form",
            data={"csrf": me["csrf"], "revision": "0", "form_label_1": "質問"},
        )
        assert revoked.status_code == 403
    assert _ticket_panel(path).form_questions == []


def test_ticket_form_save_validation_failure_preserves_entered_values(web):
    make, tmp_path = web
    path = tmp_path / "web.db"
    client = make()
    with client:
        me = _login(client)
        long_label = "あ" * 46
        response = client.post(
            f"/guilds/{GUILD}/tickets/8001/form",
            data={
                "csrf": me["csrf"],
                "revision": "0",
                "form_label_1": long_label,
                "form_style_1": "paragraph",
                "form_required_1": "1",
                "form_max_length_1": "1234",
                "form_placeholder_1": "例: 入力例",
                "form_label_2": "",
                "form_label_3": "3 番目の質問",
                "form_style_3": "short",
                "form_max_length_3": "50",
                "form_placeholder_3": "3 番目の例",
            },
            follow_redirects=False,
        )
        assert response.status_code == 400
        assert "45 文字以内" in response.text
        # 5 枠の入力がそのままフォームに残る（空の枠は既定値）。
        assert f'value="{long_label}"' in response.text
        assert 'value="3 番目の質問"' in response.text
        assert 'value="1234"' in response.text
        assert 'value="例: 入力例"' in response.text
        assert 'value="3 番目の例"' in response.text
        assert 'value="50"' in response.text
        # 保存はされていない。
        assert _ticket_panel(path).form_questions == []


def test_tickets_page_rechecks_admin_permission_without_cache(web):
    """非公開チケットの一覧を出す管理者判定は、60 秒キャッシュではなく毎回照会した権限を使う。"""
    make, _tmp = web
    client = make()
    with client:
        _login(client)
        admin_page = client.get(f"/guilds/{GUILD}/tickets")
        assert "対応中のチケット（1 件）" in admin_page.text
        # 管理者権限を失った直後（キャッシュの有効範囲内）でも一覧は隠す。
        client.oauth.permissions = MANAGE_GUILD  # type: ignore[attr-defined]
        after = client.get(f"/guilds/{GUILD}/tickets")
        assert "対応中のチケット（0 件）" in after.text
        assert "チケット #1" not in after.text


def test_web_reply_surfaces_activity_update_warning(web):
    make, tmp_path = web
    path = tmp_path / "web.db"
    asyncio.run(_enable_web_reply(path))

    async def runner(name: str, payload: dict) -> dict:
        return {
            "ok": True,
            "ticket_id": payload["ticket_id"],
            "channel_id": TICKET_CHANNEL,
            "message_id": 777,
            "length": 5,
            "activity_updated": False,
            "warning": "返信は送信されましたが、最終活動時刻を更新できませんでした。",
        }

    bot_bridge.set_action_runner(runner)
    client = make()
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/tickets/1/reply",
            data={"csrf": me["csrf"], "body": "hello"},
            follow_redirects=False,
        )
        assert response.status_code == 302
        loc = _loc(response)
        assert "saved=reply" in loc
        assert "warning=" in loc
        page = client.get(loc.replace("#ticket-1", ""))
        assert "チケットへ返信を送信しました" in page.text
        assert "最終活動時刻を更新できませんでした" in page.text
    logs = [log for log in _audit(path) if log.action == "ticket.web_reply"]
    assert logs and "最終活動時刻の更新に失敗" in str(logs[0].detail)


def test_web_reply_toggle_default_off_revision_and_audit(web):
    make, tmp_path = web
    path = tmp_path / "web.db"
    client = make()
    with client:
        me = _login(client)
        on = client.post(
            f"/guilds/{GUILD}/tickets/web-reply",
            data={"csrf": me["csrf"], "revision": "0", "enabled": "1"},
            follow_redirects=False,
        )
        assert "saved=web_reply" in _loc(on)
        stored = _web_reply_settings(path)
        assert stored.enabled is True and stored.revision == 1
        logs = [log for log in _audit(path) if log.action == "ticket.web_reply_settings"]
        assert logs and logs[0].detail["changes"] == {"enabled": True}
        page = client.get(f"/guilds/{GUILD}/tickets")
        assert "現在の状態: <b>有効</b>" in page.text
        assert 'name="body"' in page.text

        # 古い revision は 409 で上書きしない。
        conflict = client.post(
            f"/guilds/{GUILD}/tickets/web-reply",
            data={"csrf": me["csrf"], "revision": "0"},
            follow_redirects=False,
        )
        assert conflict.status_code == 409
        assert _web_reply_settings(path).enabled is True

        # 同じ値（変わらない）は保存しない。
        unchanged = client.post(
            f"/guilds/{GUILD}/tickets/web-reply",
            data={"csrf": me["csrf"], "revision": "1", "enabled": "1"},
            follow_redirects=False,
        )
        assert "saved=unchanged" in _loc(unchanged)
        assert _web_reply_settings(path).revision == 1

        # OFF に戻せる（チェックボックス未送信）。
        off = client.post(
            f"/guilds/{GUILD}/tickets/web-reply",
            data={"csrf": me["csrf"], "revision": "1"},
            follow_redirects=False,
        )
        assert "saved=web_reply" in _loc(off)
        assert _web_reply_settings(path).enabled is False
        assert _web_reply_settings(path).revision == 2


def test_web_reply_toggle_requires_csrf_and_manage_channels(web):
    make, tmp_path = web
    path = tmp_path / "web.db"
    denied_client = make(permissions=MANAGE_GUILD | MANAGE_ROLES)
    with denied_client:
        me = _login(denied_client)
        denied = denied_client.post(
            f"/guilds/{GUILD}/tickets/web-reply",
            data={"csrf": me["csrf"], "revision": "0", "enabled": "1"},
            follow_redirects=False,
        )
        assert "error=" in _loc(denied)
        assert "チャンネルを管理" in _loc(denied)
    assert _web_reply_settings(path).enabled is False

    client = make()
    with client:
        _login(client)
        no_csrf = client.post(f"/guilds/{GUILD}/tickets/web-reply", data={"revision": "0", "enabled": "1"})
        assert no_csrf.status_code == 403
    assert _web_reply_settings(path).enabled is False


async def _enable_web_reply(path: Path) -> None:
    database = Database(path)
    await database.connect()
    try:
        await ticket_service.update_web_reply_settings(database, GUILD, enabled=True)
    finally:
        await database.close()


def test_web_reply_sends_via_bot_action_and_audits_metadata_only(web):
    make, tmp_path = web
    path = tmp_path / "web.db"
    asyncio.run(_enable_web_reply(path))
    calls: list[tuple[str, dict]] = []

    async def runner(name: str, payload: dict) -> dict:
        calls.append((name, payload))
        return {
            "ok": True,
            "ticket_id": payload["ticket_id"],
            "channel_id": TICKET_CHANNEL,
            "message_id": 555,
            "length": 5,
        }

    bot_bridge.set_action_runner(runner)
    client = make()
    body = "こんにちは **太字** <@123>"
    with client:
        me = _login(client)
        response = client.post(
            f"/guilds/{GUILD}/tickets/1/reply",
            data={"csrf": me["csrf"], "body": body},
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert "saved=reply" in _loc(response)
        page = client.get(f"/guilds/{GUILD}/tickets?saved=reply")
        assert "チケットへ返信を送信しました" in page.text
    assert len(calls) == 1
    action, payload = calls[0]
    assert action == "ticket.web_reply"
    assert payload == {
        "guild_id": GUILD,
        "ticket_id": 1,
        "body": body,
        "actor_id": "1",
        "actor_name": "テスター",
    }
    logs = [log for log in _audit(path) if log.action == "ticket.web_reply"]
    assert len(logs) == 1
    dumped = str(logs[0].detail)
    assert body not in dumped
    assert "555" in dumped
    assert logs[0].detail["changes"]
    assert "こんにちは" not in dumped


def test_web_reply_clamps_body_and_escapes_error_message(web):
    make, tmp_path = web
    path = tmp_path / "web.db"
    asyncio.run(_enable_web_reply(path))
    captured: list[dict] = []

    async def runner(name: str, payload: dict) -> dict:
        captured.append(payload)
        return {"ok": True, "message_id": 1, "length": len(payload["body"])}

    bot_bridge.set_action_runner(runner)
    client = make()
    with client:
        me = _login(client)
        long_body = "あ" * 2500
        response = client.post(
            f"/guilds/{GUILD}/tickets/1/reply",
            data={"csrf": me["csrf"], "body": long_body},
            follow_redirects=False,
        )
        assert "saved=reply" in _loc(response)
    assert len(captured) == 1
    assert captured[0]["body"] == "あ" * ticket_service.WEB_REPLY_MAX_LENGTH

    async def failing_runner(name: str, payload: dict) -> dict:
        return {"ok": False, "reason": "<script>alert('xss')</script>"}

    bot_bridge.set_action_runner(failing_runner)
    client2 = make()
    with client2:
        _login(client2)
        bad = client2.post(
            f"/guilds/{GUILD}/tickets/1/reply",
            data={"csrf": client2.get("/api/me").json()["csrf"], "body": "hello"},
            follow_redirects=False,
        )
        assert "error=" in _loc(bad)
        page = client2.get(_loc(bad))
        assert "<script>alert('xss')</script>" not in page.text
        assert "&lt;script&gt;alert(&#39;xss&#39;)&lt;/script&gt;" in page.text


def test_web_reply_checks_enabled_ticket_state_body_and_bot(web):
    make, tmp_path = web
    path = tmp_path / "web.db"

    def post(client, data):
        me = client.get("/api/me").json()
        return client.post(
            f"/guilds/{GUILD}/tickets/1/reply",
            data={"csrf": me["csrf"], **data},
            follow_redirects=False,
        )

    # 既定 OFF では送らない。
    client = make()
    with client:
        _login(client)
        disabled = post(client, {"body": "hello"})
        assert "Web からの返信は無効" in _loc(disabled)

    asyncio.run(_enable_web_reply(path))
    with client:
        empty = post(client, {"body": "   "})
        assert "返信内容を入力してください" in _loc(empty)
        # Bot 未起動（アクションランナーなし）。
        offline = post(client, {"body": "hello"})
        assert "Bot が起動していない" in _loc(offline)
        # 存在しないチケット。
        bad_id = client.post(
            f"/guilds/{GUILD}/tickets/999/reply",
            data={"csrf": client.get("/api/me").json()["csrf"], "body": "hello"},
            follow_redirects=False,
        )
        assert "チケットが見つかりません" in _loc(bad_id)

    # 閉じたチケットには送らない。
    async def close_ticket() -> None:
        database = Database(path)
        await database.connect()
        try:
            await ticket_service.close_ticket(database, TICKET_CHANNEL, STAFF)
        finally:
            await database.close()

    asyncio.run(close_ticket())
    with client:
        closed = post(client, {"body": "hello"})
        assert "すでに閉じています" in _loc(closed)


def test_web_reply_allows_manage_guild_and_requires_csrf_and_permission_recheck(web):
    make, tmp_path = web
    path = tmp_path / "web.db"
    asyncio.run(_enable_web_reply(path))
    calls: list[str] = []

    async def runner(name: str, payload: dict) -> dict:
        calls.append(name)
        return {"ok": True, "message_id": 10, "length": len(payload["body"])}

    bot_bridge.set_action_runner(runner)

    # 「サーバーを管理」だけでも返信できる（チケットのスタッフ基準と並列に許可）。
    client = make(permissions=MANAGE_GUILD)
    with client:
        me = _login(client)
        ok = client.post(
            f"/guilds/{GUILD}/tickets/1/reply",
            data={"csrf": me["csrf"], "body": "hello"},
            follow_redirects=False,
        )
        assert "saved=reply" in _loc(ok)

    # CSRF なしは 403。
    client2 = make()
    with client2:
        _login(client2)
        no_csrf = client2.post(f"/guilds/{GUILD}/tickets/1/reply", data={"body": "hello"})
        assert no_csrf.status_code == 403

    # ログイン後に権限を剥奪されたら 403。
    client3 = make()
    with client3:
        me = _login(client3)
        assert client3.get(f"/guilds/{GUILD}/tickets").status_code == 200
        client3.oauth.revoked = True  # type: ignore[attr-defined]
        revoked = client3.post(
            f"/guilds/{GUILD}/tickets/1/reply",
            data={"csrf": me["csrf"], "body": "hello"},
        )
        assert revoked.status_code == 403


def test_web_reply_rate_limits_repeated_submissions_from_the_same_staff(web):
    make, tmp_path = web
    path = tmp_path / "web.db"
    asyncio.run(_enable_web_reply(path))
    calls: list[str] = []

    async def runner(name: str, payload: dict) -> dict:
        calls.append(name)
        return {"ok": True, "message_id": 10 + len(calls), "length": len(payload["body"])}

    bot_bridge.set_action_runner(runner)
    client = make()
    with client:
        me = _login(client)
        last = None
        for index in range(ticket_service.WEB_REPLY_MAX_PER_WINDOW + 1):
            last = client.post(
                f"/guilds/{GUILD}/tickets/1/reply",
                data={"csrf": me["csrf"], "body": f"message {index}"},
                follow_redirects=False,
            )
        assert last is not None
        assert "返信が続いています" in _loc(last)
        assert len(calls) == ticket_service.WEB_REPLY_MAX_PER_WINDOW


def test_tickets_page_filters_open_tickets_by_actor_channel_access(web):
    """対応中チケット（非公開チャンネル）は実行者が閲覧できるものだけを表示する。"""
    make, _tmp = web
    client = make(permissions=MANAGE_GUILD)
    with client:
        me = _login(client)
        # Bot 未起動（実効権限を確認できない）なら管理者以外には見せない。
        hidden = client.get(f"/guilds/{GUILD}/tickets")
        assert "対応中のチケット（0 件）" in hidden.text
        assert "確認できないため" in hidden.text
        assert "チケット #1" not in hidden.text
        assert "チケット #1（#ticket-0001-creator）" not in hidden.text

        # Bot が確認できるときは、閲覧できるチャンネルだけを出す。
        calls: list[tuple[str, dict]] = []

        async def runner(name: str, payload: dict) -> dict:
            calls.append((name, payload))
            if name == "ticket.visible_channels":
                return {"ok": True, "visible": [TICKET_CHANNEL]}
            return {"ok": True, "message_id": 77, "length": 5}

        bot_bridge.set_action_runner(runner)
        shown = client.get(f"/guilds/{GUILD}/tickets")
        assert "対応中のチケット（1 件）" in shown.text
        assert "チケット #1" in shown.text
        assert calls and calls[0][0] == "ticket.visible_channels"
        assert calls[0][1] == {"guild_id": GUILD, "actor_id": "1", "channel_ids": [TICKET_CHANNEL]}

        # 閲覧できるチケットが無いときは 0 件（確認できない案内は出さない）。
        async def none_visible(name: str, payload: dict) -> dict:
            return {"ok": True, "visible": []}

        bot_bridge.set_action_runner(none_visible)
        empty = client.get(f"/guilds/{GUILD}/tickets")
        assert "対応中のチケット（0 件）" in empty.text
        assert "確認できないため" not in empty.text

        # 確認に失敗したときは安全側で隠す。
        async def broken(name: str, payload: dict) -> dict:
            return {"ok": False, "visible": [], "reason": "メンバーを確認できませんでした。"}

        bot_bridge.set_action_runner(broken)
        failed = client.get(f"/guilds/{GUILD}/tickets")
        assert "対応中のチケット（0 件）" in failed.text
        assert "確認できないため" in failed.text

        # 返信時も Bot 側で閲覧権限が無ければ理由が画面に出る（送信されない）。
        asyncio.run(_enable_web_reply_path(_tmp / "web.db"))

        async def deny_reply(name: str, payload: dict) -> dict:
            if name == "ticket.visible_channels":
                return {"ok": True, "visible": [TICKET_CHANNEL]}
            return {"ok": False, "reason": "このチケットチャンネルを見る権限がないため返信できません。"}

        bot_bridge.set_action_runner(deny_reply)
        denied = client.post(
            f"/guilds/{GUILD}/tickets/1/reply",
            data={"csrf": me["csrf"], "body": "hello"},
            follow_redirects=False,
        )
        assert "見る権限がないため返信できません" in _loc(denied)


async def _enable_web_reply_path(path: Path) -> None:
    database = Database(path)
    await database.connect()
    try:
        await ticket_service.update_web_reply_settings(database, GUILD, enabled=True)
    finally:
        await database.close()


def test_tickets_page_shows_tickets_to_manage_channels_staff_when_visible(web):
    make, _tmp = web
    client = make(permissions=MANAGE_GUILD | MANAGE_CHANNELS)
    calls: list[str] = []

    async def runner(name: str, payload: dict) -> dict:
        calls.append(name)
        return {"ok": True, "visible": [TICKET_CHANNEL]}

    bot_bridge.set_action_runner(runner)
    with client:
        _login(client)
        page = client.get(f"/guilds/{GUILD}/tickets")
        assert "対応中のチケット（1 件）" in page.text
        assert "チケット #1" in page.text
    assert calls == ["ticket.visible_channels"]
