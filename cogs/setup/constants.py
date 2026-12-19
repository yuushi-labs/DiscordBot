"""`/setup` ウィザード・ダッシュボードで共有する定数と下書きのキー。

複数のモジュールから参照する値だけを置く（画面や保存の挙動は各機能モジュール側）。
"""

from __future__ import annotations

from services import setup_apply

PRESET_LABELS: dict[str, str] = {
    "relaxed": "🟢 ゆるめ",
    "standard": "🟡 標準",
    "strict": "🔴 厳格",
}

PRESET_SUMMARIES: dict[str, str] = {
    "relaxed": "誤検知を最優先で避けます。警告・削除が中心で、自動タイムアウト以上はあまり行いません。",
    "standard": "警告 → タイムアウトの段階的処置をひと通り動かします。推奨。",
    "strict": "しきい値を低くして早めに止めます。新規アカウントの参加制限も強めます。",
}

STEP_ORDER = ("preset", "log", "roles", "quarantine", "ai")

# AI 設定として下書き・保存の対象になるキー（部分適用の規則は `services/setup_apply.py`）。
_AI_KEYS = setup_apply.AI_KEYS

_AI_OUT_ACTION_LABELS = {
    "delete": "削除のみ",
    "warn": "削除＋警告",
    "timeout": "削除＋タイムアウト",
}

# ウェルカム文面 Modal の寿命（秒）。固定 custom_id を使わないため、開いたまま放置した分は自動で破棄する。
WELCOME_MODAL_TIMEOUT_SECONDS = 300.0

# 数値詳細 Modal の入力上限は保存層と共有する（`services/heat.py` の MAX_*）。
# 経路（Modal・ダッシュボード・サービス直接呼び出し）で上限が食い違わないようにするため。

_WEIGHT_KEYS = ("invite", "everyone", "mass_mention", "emoji", "link")
_THRESHOLD_KEYS = ("delete", "warn", "timeout", "quarantine", "kick", "ban")


# --------------------------------------------------------------------------- #
# 部分適用（適用できる分だけ保存し、できなかった項目と理由を残す）
# --------------------------------------------------------------------------- #
# 部分適用の規則（保存するまとまり・保存結果の照合・保留理由の確定）は
# `services/setup_apply.py` に置く。ここでは名前をそのまま使う。
_ROLE_KEYS = setup_apply.ROLE_KEYS
_BASE_KEYS = setup_apply.BASE_KEYS
_SAVE_GROUP_KEYS = setup_apply.SAVE_GROUP_KEYS
_changed_item_keys = setup_apply.changed_item_keys
_value_saved = setup_apply.value_saved
_reasons_still_valid = setup_apply.reasons_still_valid


# --------------------------------------------------------------------------- #
# 司令塔（第 1 弾）: 機能チェックリスト・一括プリフライト・部分適用
# --------------------------------------------------------------------------- #
# 下書きの項目名（部分適用で「できなかった項目」を日本語で出す）。
_ITEM_LABELS: dict[str, str] = {
    "preset": "プリセット",
    "dry_run": "お試し監視（ドライラン）",
    "ephemeral_public_commands": "一般コマンドの返信表示",
    "log_channel_id": "ログチャンネル",
    "admin_role_ids": "管理者/Mod ロール",
    "exempt_role_ids": "除外ロール",
    "quarantine_role_id": "隔離ロール",
    "ai_moderation_enabled": "AI 監視の ON/OFF",
    "ai_dry_run": "AI ドライラン",
    "ai_excluded_channel_ids": "AI の除外チャンネル",
    "ai_gray_threshold": "AI グレー帯しきい値",
    "ai_out_threshold": "AI アウト帯しきい値",
    "ai_gray_heat": "AI グレー帯 Heat",
    "ai_out_heat": "AI アウト帯 Heat",
    "ai_out_action": "AI アウト帯の処置",
    "ai_min_confidence": "AI 確信度の下限",
}


# 記録に失敗した作成物をセッションに控える下書きのキー（設定項目ではない）。
PENDING_ASSET_KEY = "_pending_assets"
RETRY_KEYS_KEY = "_retry_keys"
"""前回の保存で保留になった項目（選び直して現在の値に戻したら、その理由だけを消す）。"""
EDITED_KEYS_KEY = "_edited_keys"
"""利用者がその画面で**実際に選んだ・変えた**項目。

`_goto()` は下書きに現在値を補うため、「下書きの値が現在と同じ」だけでは「選び直して
戻した」と言えない（触っていない項目まで保留理由が消える）。選択・変更のハンドラだけが
この印を付け、`_finish_setup_locked()` は印のある項目だけを「戻した」と判定する。
保存のたびに次の試行用の下書きを作るときは引き継がない（選択の記録は 1 回の試行のもの）。
"""
