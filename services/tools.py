"""軽い便利ツールのロジック（サイコロ・選択・Embed 内容の検証）。

Discord へ送る Embed の組み立ては `cogs/tools.py`。ここでは入力の解析と検証だけを行う。
"""

from __future__ import annotations

import random
import re
from dataclasses import dataclass, field

DICE_RE = re.compile(r"^\s*(?:(\d{1,3})\s*)?[dD]\s*(\d{1,4})\s*(?:([+-])\s*(\d{1,4}))?\s*$")
MAX_DICE = 100
MAX_SIDES = 1000
MAX_MODIFIER = 1000
MAX_CHOICES = 10
MAX_CHOICE_LENGTH = 80
MAX_TITLE = 256
MAX_DESCRIPTION = 4000
MAX_FOOTER = 2048
# Discord の Embed 全体（タイトル・本文・フィールド・フッター・作成者名）の合計上限
MAX_EMBED_TOTAL = 6000
_SEPARATOR_RE = re.compile(r"[|\n]+")


@dataclass(slots=True)
class DiceResult:
    count: int
    sides: int
    modifier: int
    rolls: list[int] = field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(self.rolls) + self.modifier

    @property
    def notation(self) -> str:
        text = f"{self.count}d{self.sides}"
        if self.modifier:
            text += f"{self.modifier:+d}"
        return text

    @property
    def detail(self) -> str:
        return " + ".join(str(value) for value in self.rolls) + (
            f" {'+' if self.modifier > 0 else '-'} {abs(self.modifier)}" if self.modifier else ""
        )


@dataclass(slots=True)
class EmbedContent:
    title: str
    description: str
    color: int | None = None
    footer: str = ""


def roll_dice(notation: str, *, rng: random.Random | None = None) -> DiceResult:
    """`2d6+3` / `d20` 形式のサイコロを振る。不正な指定は `ValueError`。"""
    match = DICE_RE.match(notation or "")
    if not match:
        raise ValueError("サイコロは `2d6` / `d20` / `1d8+2` の形式で指定してください。")
    count = int(match.group(1) or 1)
    sides = int(match.group(2))
    modifier = int(match.group(4) or 0)
    if match.group(3) == "-":
        modifier = -modifier
    if count < 1 or count > MAX_DICE:
        raise ValueError(f"サイコロの個数は 1〜{MAX_DICE} 個にしてください。")
    if sides < 2 or sides > MAX_SIDES:
        raise ValueError(f"面数は 2〜{MAX_SIDES} にしてください。")
    if abs(modifier) > MAX_MODIFIER:
        raise ValueError(f"修正値は ±{MAX_MODIFIER} 以内にしてください。")
    generator = rng or random.Random()
    rolls = [generator.randint(1, sides) for _ in range(count)]
    return DiceResult(count=count, sides=sides, modifier=modifier, rolls=rolls)


def parse_choices(raw: str) -> list[str]:
    """`|` または改行区切りの候補を 2〜10 個に整える。"""
    parts = _SEPARATOR_RE.split(raw or "")
    choices = [part.strip() for part in parts if part and part.strip()]
    if len(choices) < 2:
        raise ValueError("候補は 2 つ以上指定してください（`|` で区切ります）。")
    if len(choices) > MAX_CHOICES:
        raise ValueError(f"候補は {MAX_CHOICES} 個までです。")
    for choice in choices:
        if len(choice) > MAX_CHOICE_LENGTH:
            raise ValueError(f"候補は 1 つ {MAX_CHOICE_LENGTH} 文字以内にしてください。")
    return choices


def choose(raw: str, *, rng: random.Random | None = None) -> str:
    choices = parse_choices(raw)
    return (rng or random.Random()).choice(choices)


def flip_coin(*, rng: random.Random | None = None) -> str:
    return (rng or random.Random()).choice(("表", "裏"))


def parse_color(text: str | None) -> int | None:
    """`#5865F2` / `5865F2` / `0x5865F2` を整数へ変換する（空なら `None`）。"""
    if text is None or not str(text).strip():
        return None
    value = str(text).strip().lower()
    if value.startswith("0x"):
        value = value[2:]
    value = value.lstrip("#")
    if not re.fullmatch(r"[0-9a-f]{6}", value):
        raise ValueError("色は `#5865F2` のような 16 進数 6 桁で指定してください。")
    return int(value, 16)


def normalize_embed(
    *,
    title: str,
    description: str,
    color: str | None = None,
    footer: str | None = None,
) -> EmbedContent:
    """Embed の内容を検証して長さを切り詰める（タイトルと本文は必須）。"""
    clean_title = (title or "").strip()
    clean_description = (description or "").strip()
    if not clean_title and not clean_description:
        raise ValueError("タイトルか本文のどちらかを入力してください。")
    if len(clean_title) > MAX_TITLE:
        raise ValueError(f"タイトルは {MAX_TITLE} 文字以内にしてください。")
    if len(clean_description) > MAX_DESCRIPTION:
        raise ValueError(f"本文は {MAX_DESCRIPTION} 文字以内にしてください。")
    clean_footer = (footer or "").strip()
    if len(clean_footer) > MAX_FOOTER:
        raise ValueError(f"フッターは {MAX_FOOTER} 文字以内にしてください。")
    total = len(clean_title) + len(clean_description) + len(clean_footer)
    if total > MAX_EMBED_TOTAL:
        raise ValueError(f"Embed の合計文字数は {MAX_EMBED_TOTAL} 文字以内にしてください（現在 {total} 文字）。")
    return EmbedContent(
        title=clean_title,
        description=clean_description,
        color=parse_color(color),
        footer=clean_footer,
    )
