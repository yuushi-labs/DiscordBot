## 変更内容

### 1. `enable` / `disable` を `/xxx toggle [state]` に統合（levels・logging・sticky・starboard・backup auto）

- `state` を省略すると現在の逆へ切り替え、`on` / `off` を指定するとその状態に固定します（プレフィックスでは `true` / `オン` なども受理）。
- **応答に必ず「変更前 → 変更後」**（例: `OFF → ON`）を表示し、詳細監査ログが ON のギルドでは `settings_update`（バックアップは `backup_settings_update`）にも同じ変更前後を記録します。`toggle` は冪等ではないため、同じ状態への `on` と反転の区別がつかないことがないようにしています。
- **ON にする側の事前条件は省略していません**:
  - `logging`: 送信先が未設定 / 削除済み / `@everyone` が閲覧できる公開チャンネル / Bot に送信・埋め込みリンク権限が無い場合は ON にしません（従来の `/logging enable` と同じ検証）。
  - `starboard`: 転載先が未設定・公開/NSFW・Bot 権限不足なら ON にしません。
  - `sticky`: ON で登録済みを貼り直し、OFF は進行中の貼り直しを待ってから予約を取り消します（従来の手順と同じ。待機中に他の管理者が ON に戻した場合の警告も維持）。
  - `levels`: OFF で未確定 XP を破棄します。
  - 変化が無いときは何も書き換えず「変更はありません」を返します。
- **後方互換**: スラッシュ一覧を整理するため旧 `enable` / `disable`（`backup auto` は `on` / `off`）はスラッシュから外し、`.!` のプレフィックス限定の互換（`with_app_command=False`）として残しました。`/help` はスラッシュに同期されない互換コマンドを一覧・使い方に出しません（`cogs/help.py` の `is_prefix_only`）。

### 2. `/levels` の整理

- `/levels exclude` / `/levels include` → **`/levels channel <channel>`** に統合。未除外なら除外に追加、除外中なら対象に戻すトグル動作で、応答に現在の除外状態（`対象 → 除外` / `除外中 → 対象`）を出します。
- `/levels reward` / `reward_add` / `reward_remove` → **`/levels reward type:<list|add|remove> [level] [role]`** に統合。`type:add` は `level` と `role` が必須で、既存の `reward_role_problem()`（危険権限・チャンネル上書き・Bot 階層・`managed`/`@everyone`・予約ロール）をそのまま通します。`type` 省略時は一覧です。

### 3. `/setup` の拡張（levels / welcome）

- ダッシュボードに **`🏆 レベル ON/OFF`** と **`👋 ウェルカム設定`** を追加し、Embed に両機能の現在状態（ON/OFF・通知先）を表示。
- レベル ON/OFF は `/levels toggle` と同じ **`administrator`** を要求し、レベル Cog の `apply_enabled_change()` を通します（同じ `_flush_lock`・設定キャッシュ・OFF 時のバッファ破棄・監査記録）。Cog 未ロード時は何も変えずに案内。
- ウェルカムは `/welcome setup` と同じ **`manage_guild`**。ON/OFF・通知先チャンネル（Bot の閲覧/送信/埋め込みリンク権限を確認）・入室/退室メッセージの文面（Modal）を編集でき、`services/welcome.update_settings()` の検証（空文字・文字数・予約ロールの重なり）を通します。ON で通知先が未設定なら警告を出します（設定自体は `/welcome` と同じく許可）。
- どちらの変更も `settings_update` の監査記録に変更前後を残します。

## 追加・削除したコマンド

| 変更 | コマンド |
| --- | --- |
| 追加（スラッシュ） | `/levels toggle [state]` `/levels channel <channel>`・`/logging toggle [state]`・`/sticky toggle [state]`・`/starboard toggle [state]`・`/backup auto toggle [state]` |
| 統合（スラッシュ） | `/levels reward type:<list\|add\|remove> [level] [role]`（旧 `reward` / `reward_add` / `reward_remove`） |
| スラッシュから削除（`.!` 限定の互換として継続） | `/levels enable` `disable` `exclude` `include` `reward_add` `reward_remove`・`/logging enable` `disable`・`/sticky enable` `disable`・`/starboard enable` `disable`・`/backup auto on` `off` |
| ダッシュボード | `setup:dashboard:levels`・`setup:dashboard:welcome`・`setup:welcome:toggle`・`setup:welcome:channel`・`setup:welcome:message`・`setup:welcome:modal`・`setup:welcome:back` |

## カタログ更新

- `cogs/README.md`: 一覧表と Cog 詳細（logging / levels / sticky / starboard / backup / setup）のコマンド欄・永続 View の `custom_id`・権限・備考を更新。
- `SPEC.md`: 9.5（ダッシュボードのボタンと権限）、9.12（logging）、9.13（levels）、9.14（sticky）、9.15（backup auto）、9.17（starboard）を更新し、12 章の決定履歴に 2026-12-12 の項目を追加。

## 動作確認

- `ruff check .` / `ruff format --check .`: クリーン。
- `pytest`: 1060 tests 全パス（CI と同じ分割で実行）。
- 追加テスト `tests/test_toggle_commands.py`（22 件）: `state` の解釈、スラッシュ一覧（`toggle` があり `enable`/`disable` が無い）、プレフィックス互換が残ること、`/help` が互換コマンドをスラッシュとして出さないこと、各 `toggle` の「変更前 → 変更後」表示・事前条件・バッファ破棄・監査記録、`/levels channel` のトグル、`/levels reward type:...` の必須引数と追加/削除、`/setup` のレベル切替（`apply_enabled_change`）とウェルカム設定（サービス検証・監査記録・Modal の空文字拒否）、ダッシュボード/ウェルカム View の `custom_id`。
- `main`（PR #19 マージ後）を取り込み、`SPEC.md` / `cogs/README.md` の競合を解消済み。

Qodo `/review` の指摘は最終 head まで追随して対応します。
