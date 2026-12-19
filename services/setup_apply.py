"""`/setup` の**部分適用の規則**（Discord 非依存）。

Cog（`cogs/setup/`）が持っていた次の判断をここへ集め、Web など他の入口からも同じ規則を
使えるようにする（コーディングガイドライン「DB 操作やコアロジックを `cogs/` 内に直接書かない」）。

- 下書きのうち、どの項目が実際に変わったか（画面を開いた時点の値 `base` を基準にできる）
- どのまとまりの順で保存するか（ロール群 → ログチャンネル → 基本設定 → AI）
- 保存後に、指定した値が実際に入ったか（同時更新で書き込みを見送られた場合との区別）
- 残すべき保留理由（すでに値が入っている項目の古い失敗理由は残さない）

ライブの権限・ロール検証と画面の描画は Cog に残す。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from services.guild_settings import GuildSettings

# AI 設定として下書き・保存の対象になるキー（編集開始時の値との比較に使う）。
AI_KEYS: tuple[str, ...] = (
    "ai_moderation_enabled",
    "ai_dry_run",
    "ai_excluded_channel_ids",
    "ai_gray_threshold",
    "ai_out_threshold",
    "ai_gray_heat",
    "ai_out_heat",
    "ai_out_action",
    "ai_min_confidence",
)

# ロールは重なり判定のため 3 項目を一緒に扱う。
ROLE_KEYS: tuple[str, ...] = ("admin_role_ids", "exempt_role_ids", "quarantine_role_id")

# 画面を開いた時点の値を控えておく項目（触っていない項目を古い下書き値で上書きしないため）。
BASE_KEYS: tuple[str, ...] = (
    "preset",
    "dry_run",
    "log_channel_id",
    "ephemeral_public_commands",
    *ROLE_KEYS,
)

# 下書きを保存するまとまり（この順に 1 トランザクションずつ保存する）。
SAVE_GROUP_KEYS: tuple[tuple[str, ...], ...] = (
    ROLE_KEYS,
    ("log_channel_id",),
    ("preset", "dry_run", "ephemeral_public_commands"),
    AI_KEYS,
)


def ai_changes(draft: Mapping[str, Any], current: GuildSettings) -> dict[str, Any]:
    """下書きの AI 設定のうち「利用者が実際に変えた」項目だけを返す。

    `_ai_base`（編集開始時の値）があればそれを基準にする。ダッシュボードを開いている間に
    `/ai off` などで別の変更が入っても、触っていない項目を古い値で上書きしない。
    """
    base = draft.get("_ai_base")
    changes: dict[str, Any] = {}
    for key in AI_KEYS:
        if key not in draft:
            continue
        value = draft[key]
        if isinstance(base, Mapping) and base.get(key) == value:
            continue
        if isinstance(getattr(current, key), list):
            if sorted(value or []) != sorted(getattr(current, key) or []):
                changes[key] = list(value or [])
        elif value != getattr(current, key):
            changes[key] = value
    return changes


def changed_item_keys(
    draft: Mapping[str, Any],
    current: GuildSettings,
    *,
    base: Mapping[str, Any] | None = None,
) -> set[str]:
    """下書きのうち、いまの設定から実際に変わっている項目（部分適用の対象）。

    ダッシュボードから 1 項目だけ変えたとき、触っていない項目を「できなかった項目」
    として出さないため、変わった項目だけを保存・検証の対象にする。

    `base`（`_settings_base`＝画面を開いた時点の値）があればそれを基準にする。画面を開いて
    いる間に別の管理者が変更しても、触っていない項目を古い下書き値で上書きしない。
    """

    def was(key: str, current_value: Any) -> Any:
        """比較の基準値（画面を開いた時点の値があればそれ、無ければいまの設定）。"""
        if isinstance(base, Mapping) and key in base:
            return base[key]
        return current_value

    changed: set[str] = set()
    if "preset" in draft and draft["preset"] and draft["preset"] != was("preset", current.preset):
        changed.add("preset")
    if "dry_run" in draft and bool(draft["dry_run"]) != bool(was("dry_run", current.dry_run)):
        changed.add("dry_run")
    if "log_channel_id" in draft and draft["log_channel_id"] != was("log_channel_id", current.log_channel_id):
        changed.add("log_channel_id")
    if "admin_role_ids" in draft and set(draft["admin_role_ids"] or []) != set(
        was("admin_role_ids", current.admin_role_ids) or []
    ):
        changed.add("admin_role_ids")
    if "exempt_role_ids" in draft and set(draft["exempt_role_ids"] or []) != set(
        was("exempt_role_ids", current.exempt_role_ids) or []
    ):
        changed.add("exempt_role_ids")
    if "quarantine_role_id" in draft and draft["quarantine_role_id"] != was(
        "quarantine_role_id", current.quarantine_role_id
    ):
        changed.add("quarantine_role_id")
    if "ephemeral_public_commands" in draft and bool(draft["ephemeral_public_commands"]) != bool(
        was("ephemeral_public_commands", current.ephemeral_public_commands)
    ):
        changed.add("ephemeral_public_commands")
    changed |= set(ai_changes(draft, current))
    return changed


def save_groups(dirty: set[str], *, dry_run_first: bool = False) -> list[list[str]]:
    """保存するまとまり（`dirty` に含まれる項目だけ）を、保存する順に返す。

    `dry_run_first=True`（**ドライランを OFF → ON にする保存**）のときは `dry_run` だけを
    先頭のまとまりにする。ロール群を先に確定させると、基本設定の保存に失敗したときに
    「新しい隔離ロール＋ドライラン OFF」＝実際に処置が動く状態が残り得るため、試験運用への
    切り替えを先に確定させる（ON に戻すのは安全側なので、他の項目の順は変えない）。
    """
    groups: list[list[str]] = []
    for keys in SAVE_GROUP_KEYS:
        present = [key for key in keys if key in dirty]
        if dry_run_first and "dry_run" in present:
            present = [key for key in present if key != "dry_run"]
        if present:
            groups.append(present)
    if dry_run_first and "dry_run" in dirty:
        groups.insert(0, ["dry_run"])
    return groups


def value_saved(settings: GuildSettings, key: str, value: Any) -> bool:
    """保存後の設定が、指定した値になっているか（同時更新で書き込みを見送られた場合と区別する）。"""
    actual = getattr(settings, key, None)
    if isinstance(actual, list):
        return set(actual) == set(value or [])
    if key in {"dry_run", "ephemeral_public_commands", "ai_moderation_enabled", "ai_dry_run"}:
        return bool(actual) == bool(value)
    try:
        if key in {"quarantine_role_id", "log_channel_id"}:
            return (int(actual) if actual is not None else None) == (int(value) if value not in (None, "") else None)
        if actual is None or value is None:
            return False
        if key in {"ai_gray_heat", "ai_out_heat", "ai_min_confidence"}:
            return abs(float(actual) - float(value)) < 1e-9
        if key in {"ai_gray_threshold", "ai_out_threshold"}:
            return int(actual) == int(value)
    except (TypeError, ValueError):
        return False
    return actual == value


def reasons_still_valid(
    draft: Mapping[str, Any],
    settings: GuildSettings,
    skipped: Mapping[str, str],
) -> dict[str, str]:
    """保存後の設定で値が入っている項目の失敗理由は残さない。

    理由を残すまでの間に、別の管理者の保存で同じ値が入っていることがある。古い失敗理由で
    「要手動対応」に戻さないよう、理由を確定する直前に最新の設定と比べる。
    """
    return {
        key: reason for key, reason in skipped.items() if key not in draft or not value_saved(settings, key, draft[key])
    }
