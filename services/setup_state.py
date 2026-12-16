"""`/setup` が作ったものの記録（作成したロール・チャンネルの ID と、保存できなかった理由）。

初期セットアップの司令塔 第 1 弾のうち、次の 2 つを扱う。

1. **作成したロール・チャンネルを ID で記録する**（名前で追わない）。`#mod-log` や隔離ロールは
   名前を変えられても同じものとして扱えるようにし、プリフライトで「作成したものが残っているか」
   を ID で確認する。同名の既存ロールを再利用した場合は、作ったものではないので記録しない。
2. **保存できなかった項目と理由を残す**（部分適用の理由残留）。権限不足などで一部だけ保存した
   とき、その理由をここへ残し、`/setup` の機能チェックリストに「要手動対応」として出す。
   次の保存で理由が解消した項目は消える（`merge_blocked()` は**今回扱った項目だけ**を置き換え、
   触っていない項目の理由は残す。すべて置き換えるのは `set_blocked()`）。

どちらもギルド単位・読み書きは `Database` のトランザクション経由。`discord` を import しない。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from services.database import Database

logger = logging.getLogger(__name__)

KIND_LOG_CHANNEL = "log_channel"
KIND_QUARANTINE_ROLE = "quarantine_role"
KINDS: frozenset[str] = frozenset({KIND_LOG_CHANNEL, KIND_QUARANTINE_ROLE})

# 保存する名前・理由の上限（Embed の項目に収まる長さ。長い名前で DB を膨らませない）。
MAX_NAME_LENGTH = 100
MAX_REASON_LENGTH = 300
# 理由を残す項目（下書きのキー）の上限。増え続けないよう、想定外のキーは捨てる。
MAX_BLOCKED_ITEMS = 20


@dataclass(frozen=True, slots=True)
class SetupAsset:
    """`/setup` が作成したロール・チャンネル（ID で記録する）。"""

    guild_id: int
    kind: str
    asset_id: int
    name: str = ""
    created_at: str = ""
    created_by: int | None = None


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _clip(text: str, limit: int) -> str:
    text = "" if text is None else str(text).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _clean_kind(kind: str) -> str:
    value = str(kind or "").strip()
    if value not in KINDS:
        raise ValueError(f"記録できない種類です: {value}")
    return value


def _clean_id(value: object) -> int:
    """ID を正の整数にする（文字列は十進数字だけを受け付ける）。

    `int("1_2")` は `12` を返すため、桁区切りの下線や符号・空白を含む文字列を
    そのまま通すと、意図しない ID を記録してしまう。文字列は `isdecimal()` で
    十進数字だけに限定してから変換する（変換時の例外処理は残す）。
    """
    if isinstance(value, bool):
        raise ValueError("ID が正しくありません。")
    if isinstance(value, str):
        text = value.strip()
        if not text.isdecimal():
            raise ValueError("ID が正しくありません。")
        value = text
    try:
        number = int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError) as error:
        raise ValueError("ID が正しくありません。") from error
    if number <= 0:
        raise ValueError("ID が正しくありません。")
    return number


def _clean_reasons(reasons: Mapping[str, str]) -> dict[str, str]:
    """理由の辞書を正規化する（空・長すぎる値・項目数の上限）。"""
    cleaned: dict[str, str] = {}
    if not isinstance(reasons, Mapping):
        return cleaned
    for key, reason in reasons.items():
        text = _clip(str(reason or ""), MAX_REASON_LENGTH)
        if not text:
            continue
        cleaned[_clip(str(key), 60)] = text
        if len(cleaned) >= MAX_BLOCKED_ITEMS:
            break
    return cleaned


async def record_asset(
    db: Database,
    guild_id: int,
    *,
    kind: str,
    asset_id: int,
    name: str = "",
    created_by: int | None = None,
) -> SetupAsset:
    """作成したロール・チャンネルを ID で記録する（同じ ID は名前・作成者を更新する）。"""
    kind = _clean_kind(kind)
    asset_id = _clean_id(asset_id)
    asset = SetupAsset(
        guild_id=int(guild_id),
        kind=kind,
        asset_id=asset_id,
        name=_clip(name, MAX_NAME_LENGTH),
        created_at=_now(),
        created_by=created_by,
    )
    async with db.transaction() as conn:
        await conn.execute(
            "INSERT INTO setup_assets (guild_id, kind, asset_id, name, created_at, created_by) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (guild_id, kind, asset_id) DO UPDATE SET name = excluded.name, "
            "created_by = COALESCE(excluded.created_by, setup_assets.created_by)",
            (
                asset.guild_id,
                asset.kind,
                asset.asset_id,
                asset.name,
                asset.created_at,
                asset.created_by,
            ),
        )
        # 実際に保存された行を返す（再記録では作成時刻と作成者は既存の値が残るため、
        # 組み立てた値ではなく DB の行を返し、直後の `list_assets()` と一致させる）。
        cursor = await conn.execute(
            "SELECT * FROM setup_assets WHERE guild_id = ? AND kind = ? AND asset_id = ?",
            (asset.guild_id, asset.kind, asset.asset_id),
        )
        row = await cursor.fetchone()
        await cursor.close()
    if row is None:
        return asset
    return SetupAsset(
        guild_id=int(row["guild_id"]),
        kind=str(row["kind"]),
        asset_id=int(row["asset_id"]),
        name=str(row["name"] or ""),
        created_at=str(row["created_at"] or ""),
        created_by=int(row["created_by"]) if row["created_by"] is not None else None,
    )


async def list_assets(db: Database, guild_id: int) -> list[SetupAsset]:
    """そのギルドで `/setup` が作成したロール・チャンネルの一覧（古い順）。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT * FROM setup_assets WHERE guild_id = ? ORDER BY created_at ASC",
            (int(guild_id),),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return [
        SetupAsset(
            guild_id=int(row["guild_id"]),
            kind=str(row["kind"]),
            asset_id=int(row["asset_id"]),
            name=str(row["name"] or ""),
            created_at=str(row["created_at"] or ""),
            created_by=int(row["created_by"]) if row["created_by"] is not None else None,
        )
        for row in rows
    ]


async def forget_asset(db: Database, guild_id: int, *, kind: str, asset_id: int) -> None:
    """記録を消す（利用者が設定から外したとき）。記録が無くても失敗にしない。"""
    kind = _clean_kind(kind)
    asset_id = _clean_id(asset_id)
    async with db.transaction() as conn:
        await conn.execute(
            "DELETE FROM setup_assets WHERE guild_id = ? AND kind = ? AND asset_id = ?",
            (int(guild_id), kind, asset_id),
        )


async def set_blocked(db: Database, guild_id: int, reasons: Mapping[str, str]) -> None:
    """保存できなかった項目と理由を置き換える（空ならすべて消す）。

    理由が無くなった項目を残さないよう、**毎回すべて置き換える**（古い理由で
    「要手動対応」が出続けないようにする）。一部の項目だけを保存したときは、
    `merge_blocked()` を使う（他の項目の理由を消さない）。
    """
    cleaned = _clean_reasons(reasons)
    async with db.transaction() as conn:
        await conn.execute("DELETE FROM setup_blocked WHERE guild_id = ?", (int(guild_id),))
        if not cleaned:
            return
        now = _now()
        await conn.executemany(
            "INSERT INTO setup_blocked (guild_id, item_key, reason, updated_at) VALUES (?, ?, ?, ?)",
            [(int(guild_id), key, reason, now) for key, reason in sorted(cleaned.items())],
        )


async def merge_blocked(
    db: Database,
    guild_id: int,
    *,
    attempted: Iterable[str],
    reasons: Mapping[str, str],
) -> dict[str, str]:
    """**今回の保存で扱った項目だけ**を置き換え、他の項目の理由は残す。

    `attempted` は今回の保存で適用を試した項目（保存できた項目とできなかった項目）。
    試していない項目の理由（前回保存できなかったまま、今回は触っていないもの）を
    消さないようにするため、読み直してからまとめて書き直す。
    """
    cleaned = _clean_reasons(reasons)
    keys = {_clip(str(key), 60) for key in attempted}
    async with db.transaction() as conn:
        cursor = await conn.execute(
            "SELECT item_key, reason FROM setup_blocked WHERE guild_id = ?",
            (int(guild_id),),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        merged = {
            str(row["item_key"]): str(row["reason"] or "")
            for row in rows
            if str(row["item_key"]) not in keys and str(row["reason"] or "")
        }
        merged.update(cleaned)
        merged = dict(sorted(merged.items())[:MAX_BLOCKED_ITEMS])
        await conn.execute("DELETE FROM setup_blocked WHERE guild_id = ?", (int(guild_id),))
        if not merged:
            return {}
        now = _now()
        await conn.executemany(
            "INSERT INTO setup_blocked (guild_id, item_key, reason, updated_at) VALUES (?, ?, ?, ?)",
            [(int(guild_id), key, reason, now) for key, reason in merged.items()],
        )
    return merged


async def list_blocked(db: Database, guild_id: int) -> dict[str, str]:
    """保存できなかった項目と理由（チェックリストに出す）。"""
    async with db.read() as conn:
        cursor = await conn.execute(
            "SELECT item_key, reason FROM setup_blocked WHERE guild_id = ? ORDER BY item_key ASC",
            (int(guild_id),),
        )
        rows = await cursor.fetchall()
        await cursor.close()
    return {str(row["item_key"]): str(row["reason"] or "") for row in rows}


async def clear_blocked(db: Database, guild_id: int) -> None:
    await set_blocked(db, guild_id, {})


def assets_payload(assets: Iterable[SetupAsset]) -> list[dict[str, object]]:
    """カタログ・プリフライトへ渡す形（辞書の並び）に直す。"""
    return [{"kind": asset.kind, "asset_id": asset.asset_id, "name": asset.name} for asset in assets]
