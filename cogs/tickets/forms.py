"""チケットの事前フォーム（作成前に Modal で質問する）の Modal と保留状態。

- パネルに `form_questions` が設定されているときだけ、パネルの「チケットを作成」を押すと
  Modal を出す（空なら従来どおりボタンですぐ作成する）。
- `custom_id` は固定（数字を埋め込まない）。Modal は `add_view` に登録せず、提出は
  `Tickets` Cog の `on_interaction`（`views.handle_form_interaction`）で受ける。
  登録した Modal は 1 回の提出成功で外れ、同時に開いたほかの人の提出が届かなくなるため
  （認証・自動ボイスの Modal と同じ方針）。
- 誰がどのパネルの Modal を開いたかは、短命の保留状態（(guild_id, user_id) → パネルと質問の
  スナップショット。既定 15 分で失効）で覚える。再起動で消えても、もう一度押せばよい
  （fail-closed: 保留が無ければチケットを作らず案内を返す）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import discord

from cogs.ui import _clip
from services import tickets as ticket_service

FORM_MODAL_ID = "tickets:form:submit"
# 質問は最大 5 問。TextInput の custom_id は数字を含めない固定の文字列にする。
ANSWER_CUSTOM_IDS: tuple[str, ...] = (
    "tickets:form:answer_a",
    "tickets:form:answer_b",
    "tickets:form:answer_c",
    "tickets:form:answer_d",
    "tickets:form:answer_e",
)
# 保留状態の寿命（秒）と、保持する人数の上限。
PENDING_FORM_TTL_SECONDS = 900
_PENDING_FORM_LIMIT = 1024


@dataclass(slots=True)
class PendingTicketForm:
    """「チケットを作成」を押した人が、これから回答するパネルの情報（スナップショット）。"""

    guild_id: int
    user_id: int
    message_id: int
    channel_id: int
    questions: list[ticket_service.TicketFormQuestion]
    expires_at: float


# 保留状態は Cog のインスタンス（`Tickets._pending_ticket_forms`）が持つ。モジュール全体の
# 可変状態にしない（拡張の再読み込みで別実体になったときに状態が分断されるのを防ぐ）。
PendingFormStore = dict[tuple[int, int], PendingTicketForm]


def _prune(store: PendingFormStore, now: float) -> None:
    for key in [key for key, value in store.items() if value.expires_at <= now]:
        store.pop(key, None)


def remember_pending_form(
    store: PendingFormStore,
    *,
    guild_id: int,
    user_id: int,
    message_id: int,
    channel_id: int,
    questions: list[ticket_service.TicketFormQuestion],
    now: float | None = None,
) -> bool:
    """事前フォームの保留状態を覚える。

    同じパネルを開き直したときは新しい内容で置き換えて `True`。別のパネルの Modal を
    開いている最中に押された場合は、古い Modal の回答が新しいパネルの質問に当てられて
    しまうため置き換えず `False` を返す（先に開いた Modal に回答するか、期限切れを待つ）。
    """
    current = time.monotonic() if now is None else float(now)
    _prune(store, current)
    key = (int(guild_id), int(user_id))
    existing = store.get(key)
    if existing is not None and existing.message_id != int(message_id):
        return False
    if existing is None and len(store) >= _PENDING_FORM_LIMIT:
        # 上限を超えたら最も期限が早いものを捨てる（期限切れを先に掃除している）。
        oldest = min(store, key=lambda item: store[item].expires_at)
        store.pop(oldest, None)
    store[key] = PendingTicketForm(
        guild_id=int(guild_id),
        user_id=int(user_id),
        message_id=int(message_id),
        channel_id=int(channel_id),
        questions=list(questions),
        expires_at=current + PENDING_FORM_TTL_SECONDS,
    )
    return True


def take_pending_form(
    store: PendingFormStore, guild_id: int, user_id: int, *, now: float | None = None
) -> PendingTicketForm | None:
    """保留状態を取り出す（1 回だけ有効。期限切れなら `None`）。"""
    current = time.monotonic() if now is None else float(now)
    pending = store.pop((int(guild_id), int(user_id)), None)
    if pending is None or pending.expires_at <= current:
        return None
    return pending


def clear_pending_forms(store: PendingFormStore) -> None:
    """保留状態をすべて捨てる（Cog のアンロード用）。"""
    store.clear()


def extract_modal_value(components: Any, custom_id: str) -> str | None:
    """Modal 提出の生ペイロード（`interaction.data`）から、部品の値を取り出す。

    Discord は TextInput を `type: 1`（ActionRow）で包む形と、`type: 18`（Label）の
    `component` に入れる形の両方を送ってくるため、入れ子をたどって `custom_id` で探す。
    """
    if isinstance(components, dict):
        if components.get("custom_id") == custom_id and isinstance(components.get("value"), str):
            return str(components["value"])
        for key in ("components", "component"):
            if key in components:
                found = extract_modal_value(components[key], custom_id)
                if found is not None:
                    return found
        return None
    if isinstance(components, (list, tuple)):
        for item in components:
            found = extract_modal_value(item, custom_id)
            if found is not None:
                return found
    return None


def _text_style(style: str) -> discord.TextStyle:
    return discord.TextStyle.paragraph if style == "paragraph" else discord.TextStyle.short


def _make_input_a(question: ticket_service.TicketFormQuestion) -> discord.ui.TextInput[Any]:
    return discord.ui.TextInput(
        custom_id="tickets:form:answer_a",
        label=question.label,
        style=_text_style(question.style),
        placeholder=question.placeholder or None,
        required=question.required,
        max_length=question.max_length,
    )


def _make_input_b(question: ticket_service.TicketFormQuestion) -> discord.ui.TextInput[Any]:
    return discord.ui.TextInput(
        custom_id="tickets:form:answer_b",
        label=question.label,
        style=_text_style(question.style),
        placeholder=question.placeholder or None,
        required=question.required,
        max_length=question.max_length,
    )


def _make_input_c(question: ticket_service.TicketFormQuestion) -> discord.ui.TextInput[Any]:
    return discord.ui.TextInput(
        custom_id="tickets:form:answer_c",
        label=question.label,
        style=_text_style(question.style),
        placeholder=question.placeholder or None,
        required=question.required,
        max_length=question.max_length,
    )


def _make_input_d(question: ticket_service.TicketFormQuestion) -> discord.ui.TextInput[Any]:
    return discord.ui.TextInput(
        custom_id="tickets:form:answer_d",
        label=question.label,
        style=_text_style(question.style),
        placeholder=question.placeholder or None,
        required=question.required,
        max_length=question.max_length,
    )


def _make_input_e(question: ticket_service.TicketFormQuestion) -> discord.ui.TextInput[Any]:
    return discord.ui.TextInput(
        custom_id="tickets:form:answer_e",
        label=question.label,
        style=_text_style(question.style),
        placeholder=question.placeholder or None,
        required=question.required,
        max_length=question.max_length,
    )


def _build_answer_inputs(
    questions: list[ticket_service.TicketFormQuestion],
) -> list[discord.ui.TextInput[Any]]:
    """質問ごとに TextInput を作る（`custom_id` は 5 個の固定スロットを順に使う）。"""
    # `custom_id=` は文字列定数で書くルール（`tests/test_structure.py`）のため、
    # スロットごとに明示的に組み立てる。
    builders = (_make_input_a, _make_input_b, _make_input_c, _make_input_d, _make_input_e)
    return [builder(question) for builder, question in zip(builders, questions, strict=False)]


class TicketFormModal(discord.ui.Modal):
    """チケットの事前フォーム（固定 `custom_id`。提出は `on_interaction` で受ける）。"""

    def __init__(self, *, panel_title: str, questions: list[ticket_service.TicketFormQuestion]) -> None:
        super().__init__(
            title=_clip(panel_title, 45) or "お問い合わせの入力",
            timeout=None,
            custom_id="tickets:form:submit",
        )
        self.questions = list(questions)
        for item in _build_answer_inputs(self.questions):
            self.add_item(item)
