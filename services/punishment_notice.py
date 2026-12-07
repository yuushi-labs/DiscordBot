"""荒らし対策で処罰したことを対象メンバーへ伝える DM の文面を組み立てる（純粋関数）。

Wick や Auttaja の口コミにある「理由も分からず黙って処罰されて不信感」を解消するため、
サーバー名・処置内容・検知項目・スタッフへの連絡先を 1 通にまとめる。
送信そのもの（Discord API・DM 拒否の握りつぶし）は `cogs/antiraid.py` の責務。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from services import moderation

MAX_GUILD_NAME = 100
MAX_RULE = 300
MAX_DETAIL = 600
MAX_DURATION = 40

STAFF_HINT = "誤検知だと思われる場合は、このサーバーのスタッフへ連絡してください。"

_MARKDOWN_RE = re.compile(r"([*_`~|>\\])")


@dataclass(slots=True, frozen=True)
class PunishmentNotice:
    """DM 1 通分のタイトルと本文。"""

    title: str
    description: str


def _clean(text: str | None, limit: int) -> str:
    """改行・連続空白を 1 つにまとめ、マークダウンを無効化して長さを抑える。"""
    value = " ".join(str(text or "").split())
    return _MARKDOWN_RE.sub(r"\\\1", value)[:limit]


def build_notice(
    *,
    guild_name: str,
    action: str,
    rule: str | None = None,
    detail: str | None = None,
    duration_text: str | None = None,
    upcoming: bool = False,
) -> PunishmentNotice:
    """処罰内容から DM のタイトル・本文を作る。

    `action` は `services/moderation.py` の `ACTION_*`（`timeout` / `quarantine` /
    `kick` / `ban` など）。知らない値はそのままラベルとして使う。
    """
    name = _clean(guild_name, MAX_GUILD_NAME) or "Discord サーバー"
    label = moderation.ACTION_LABELS.get(str(action), str(action))
    if duration_text:
        label = f"{label}（{_clean(duration_text, MAX_DURATION)}）"

    lines = [
        f"あなたは「{name}」で次の処置を受ける予定です。"
        if upcoming
        else f"あなたは「{name}」で次の処置を受けました。",
        "",
        f"**処置**: {label}",
    ]
    cleaned_rule = _clean(rule, MAX_RULE)
    if cleaned_rule:
        lines.append(f"**検知項目**: {cleaned_rule}")
    cleaned_detail = _clean(detail, MAX_DETAIL)
    if cleaned_detail:
        lines.append(f"**理由・詳細**: {cleaned_detail}")
    lines.extend(["", STAFF_HINT])
    return PunishmentNotice(title=f"【{name}】荒らし対策のお知らせ", description="\n".join(lines))
