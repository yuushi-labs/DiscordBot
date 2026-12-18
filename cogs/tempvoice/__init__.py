"""自動ボイスチャンネル（`/tempvoice`）— ハブ VC に入ると自分の部屋を作る機能（`cogs.tempvoice` パッケージ）。

「➕ 部屋を作る」のようなハブ VC に入室した人へ、個人専用のボイスチャンネルを作って移動し、
部屋主が操作できる永続コントロールパネル（ロック／非表示・人数制限・部屋名の変更・
部屋主の譲渡・メンバーのキック）を投稿する。ギルドごとの明示 opt-in（既定 OFF）で、
`/tempvoice setup` または Web ダッシュボードで ON にする。

二重生成・二重削除・誤削除を避けるための要点:

- **同時入室**: `(ギルド, ユーザー)` 単位のロックの中で「すでに持っている部屋」を DB から
  読み直し、あれば移動するだけにする。DB 側も `(guild_id, owner_id)` の一意索引で
  1 人 1 部屋を守る（ロックをすり抜けても 2 つ目は登録できない）。
- **上限**: 1 人 1 部屋・ギルド全体の同時部屋数・カテゴリの 50 チャンネル上限・ギルドの
  500 チャンネル上限を、作成の直前にまとめて判定する（`services.tempvoice.creation_problem`）。
- **空室の自動削除**: チャンネル単位のロックを取り、削除の直前にメンバー数を取り直して
  0 人を確認し、DB の行を消せた 1 回だけがチャンネルを消す（二重削除しない）。
  入室の記録も同じロックの中で行い、削除と入室が混ざらないようにする（削除が先なら
  入室を記録しない・入室が先なら削除は人数の再確認で見送られる）。
  ハブ VC 自体は絶対に消さない。
- **存在の確認**: チャンネルを取り直して 404（NotFound）だったときだけ「もう無い」と決める。
  403（権限不足）や一時的な HTTP 障害では実在するかもしれないので、記録を消さずに残す。
- **作成の取り消し**: 作った直後に失敗したときは、Discord 側の削除が成功した
  （または NotFound だった）ことを確かめてから DB 行を消す。消せなかったときは
  掃除で拾えるように記録を残し、記録の無い孤児を作らない。
- **再起動後の孤児掃除**: `on_ready` で DB 上の部屋を点検し、存在しないチャンネルの記録を
  消し、0 人の部屋を削除する（設定で OFF にできる）。部屋主が不在なら残留メンバーへ譲る。
- **権限**: Bot の `チャンネルを管理` / `メンバーを移動` を確認して案内する。部屋主が
  危険な権限を得る上書きはせず、部屋名・案内のメンションは無効化する。

機能境界ごとにモジュールを分けている（拡張のエントリポイントは `setup(bot)`）:

- `cog.py` — `TempVoice` Cog 本体（機能ごとの mixin の組み合わせ・永続 View の登録と解除）
- `constants.py` — 定数（`custom_id`・タイトル・必要権限・ハブ VC の既定名）と `ChannelLookup`
- `embeds.py` — 部屋主用コントロールパネルの Embed と、部屋主・状態の表示ラベル
- `views.py` — 永続 View（`TempVoicePanelView` / `TempVoiceDeleteConfirmView`）と Modal（人数制限・部屋名）
- `base.py` — Cog が共有する状態・ロック・共通ヘルパー（権限とハブ VC の確認・状態表示・
  メンバーとチャンネルの取得・削除・interaction への応答・監査記録）
- `commands.py` — `/tempvoice` のコマンド群と設定削除の確認処理
- `rooms.py` — 入室・退出イベント、部屋の作成・移動・空室の削除・部屋主の譲渡
- `panel.py` — コントロールパネルの投稿・更新・削除
- `actions.py` — パネル操作（ボタン・セレクト・Modal）の処理
- `overwrites.py` — ロック・非表示のチャンネル権限の上書き（控え・適用・解除・付け替え）
- `cleanup.py` — 起動時の孤児掃除

この `__init__.py` は拡張のエントリポイントと、従来 `cogs.tempvoice` から参照していた名前の
再輸出（既存の import・テストとの互換）を担う。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .cog import TempVoice
from .constants import (
    BOT_PERMISSIONS,
    DEFAULT_HUB_NAME,
    LIMIT_MODAL_TITLE,
    MODAL_LIMIT,
    MODAL_LIMIT_INPUT,
    MODAL_RENAME,
    MODAL_RENAME_INPUT,
    RENAME_MODAL_TITLE,
    ChannelLookup,
)
from .embeds import owner_label, panel_embed, room_state_labels
from .views import (
    TempVoiceDeleteConfirmView,
    TempVoiceLimitModal,
    TempVoicePanelView,
    TempVoiceRenameModal,
    extract_modal_value,
)

if TYPE_CHECKING:
    from main import DiscordBot

__all__ = [
    "BOT_PERMISSIONS",
    "DEFAULT_HUB_NAME",
    "LIMIT_MODAL_TITLE",
    "MODAL_LIMIT",
    "MODAL_LIMIT_INPUT",
    "MODAL_RENAME",
    "MODAL_RENAME_INPUT",
    "RENAME_MODAL_TITLE",
    "ChannelLookup",
    "TempVoice",
    "TempVoiceDeleteConfirmView",
    "TempVoiceLimitModal",
    "TempVoicePanelView",
    "TempVoiceRenameModal",
    "extract_modal_value",
    "owner_label",
    "panel_embed",
    "room_state_labels",
    "setup",
]


async def setup(bot: DiscordBot) -> None:
    """discord.py の拡張エントリポイント（`cogs.tempvoice` をロードする）。"""
    await bot.add_cog(TempVoice(bot))
