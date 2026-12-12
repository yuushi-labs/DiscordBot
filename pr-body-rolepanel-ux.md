## 概要

`/rolepanel` の UX・機能を改善します。パネルごとの**専用短縮ID**、**メンション不要の選択式ロール設定**、**再生成・削除・編集**を追加し、スキーマを v20 に更新しました。ゆうし＆シロと合意した安全条件（ギルド内一意・複合条件検索・確定時の全ロール再検証）を満たしています。

## 変更内容

### 1. 専用短縮ID（スキーマ v20）
- `rolepanel_panels.short_id INTEGER NOT NULL` を追加し、`UNIQUE (guild_id, short_id)` で**ギルド内だけ一意**にしました。別ギルドの同じ番号とは衝突せず、同じギルドの重複は DB が拒否します。
- 既存パネルはギルドごとに作成順（`created_at` → `rowid`）で `1, 2, 3...` を自動採番する後方互換マイグレーション。
- 新規採番は `create_panel()` の同一トランザクション内で `COALESCE(MAX(short_id), 0) + 1`（同時作成でも重複しない）。同じメッセージ ID の再登録では既存IDを維持します。
- パネル Embed 左下（footer）に `パネルID: 3` を表示。
- `add` / `remove` / `edit` / `delete` / `repost` の検索は**必ず `(guild_id, short_id)` の複合条件**（`get_panel_by_short_id`）。従来の長いメッセージ ID でも解決できます（17 桁以上はメッセージIDとして照合、どちらも `guild_id` 一致必須）。
- `panel_id` 引数に `{専用ID}: {タイトル}` の**オートコンプリート**（ギルド内最大 25 件・入力で絞り込み）。
- 認可は従来どおり `manage_roles` と押下ごとの再検証で担保し、専用IDは公開情報として扱います。

### 2. メンション不要の選択式ロール設定
- `/rolepanel create` の `roles` を任意（`str | None = None`）にしました。省略時は**実行した人だけに見える** `RoleSelect`（最大 25 個）＋「このロールで作成」を表示します（スラッシュ実行時。`.!` ではメンション指定を案内）。
- **シロ指摘の安全条件**: セレクト表示後にロールの権限・設定が変わり得るため、**作成ボタンを押した時点で全ロールを最新状態で再検証**（Bot 階層・実行者の階層・危険権限・チャンネル上書き・`managed`/`@everyone`・予約ロール）し、1 つでも外れたら保存しません。
- `/rolepanel add` / `remove` を `role: discord.Role` 型にしてスラッシュ UI のロール選択を使えるようにしました（プレフィックスではメンション・ID・名前で解決）。`add` 時も同じ再検証を行います。複数まとめて指定したいとき用に `roles`（メンション・ID・名前をカンマ区切り・任意）も残しています。

### 3. 再生成・削除・編集
- `/rolepanel repost <panel_id> [channel]`: 同じ設定・同じ `short_id` のまま指定チャンネル（省略時は元チャンネル）へ再投稿し、`message_id`/`channel_id` を付け替えて永続 View を紐づけます。旧メッセージは削除を試みます（消えていても成功扱い）。表示更新に失敗したときは登録を元へ戻し、新しい投稿を削除します。
- `/rolepanel delete <panel_id>`: **実行者本人だけが押せる**確認 Button を挟み、DB から削除して元メッセージの削除も試みます。
- `/rolepanel edit <panel_id>`: 実行者だけに見えるメニューから
  - **タイトル・説明文の Modal 編集**
  - **選択モード（`single`/`multi`）の切替**
  - **`RoleSelect` によるロールの入れ替え**
  ができます。保存時は毎回全ロールを再検証し、元メッセージの Embed と View を即座に更新します（元メッセージが消えていれば `/rolepanel repost` を案内）。
- `/rolepanel list` は専用ID・メッセージID・チャンネル・ロール数・モードを表示。

### 4. 永続 View は増やしていません
選択・編集・削除確認は一時的な（実行者限定・15 分・`custom_id` 無し・`add_view` 登録無し）View です。既存の `rolepanel:select` / `rolepanel:refresh` / `rolepanel:check` の 3 つだけを登録したままです。

## 追加・変更したコマンド

| コマンド | 変更 |
| --- | --- |
| `/rolepanel create` | `roles` を任意化＋選択メニュー、`panel_id` 表示 |
| `/rolepanel add` | `message_id`→`panel_id`（専用ID・オートコンプリート）、`role: discord.Role` |
| `/rolepanel remove` | 同上 |
| `/rolepanel edit` | **新規** |
| `/rolepanel delete` | **新規** |
| `/rolepanel repost` | **新規** |
| `/rolepanel list` | 専用IDを表示 |

## カタログ更新
- `cogs/README.md`: コマンド表・永続 View・一時UI・専用IDの説明を更新（`cogs/` 変更と同一コミット）。
- `services/README.md`: `services/rolepanel.py` の公開関数と `rolepanel_panels` の説明を更新。
- `SPEC.md`: 9.6 のコマンド表、9.7 の口コミ対応表、**9.7.1（専用ID・選択式・編集・再生成・削除の設計）**、12 章の決定履歴を追記。

## 動作確認
- `ruff check .` / `ruff format --check .` クリーン。
- `pytest`: 追加テストを含め全パス（この環境では 48 ファイル・1,000 件超。CI の Python 3.11 / 3.12 で確認）。
- 追加テスト:
  - `tests/test_rolepanel.py`: 専用IDのギルド内連番・別ギルドは 1 から、`short_id` の一意制約、`(guild_id, short_id)` 複合検索で別ギルド/別IDが取れないこと、`resolve_panel`（専用ID・メッセージID・不正値・別ギルド）、`update_panel`（検証・予約ロール拒否・失敗時に残らない）、`move_panel`（再投稿でID維持）、**v19→v20 の自動採番マイグレーション**。
  - `tests/test_rolepanel_ux.py`: **RoleSelect 表示後に危険権限が付いたロールを確定時に拒否**、安全なロールでの作成成功、編集メニューのモード切替・ロール入れ替え・Modal 編集・予約ロール化の拒否・空タイトル拒否、repost（専用ID維持＋旧メッセージ削除）、delete（実行者以外は不可・確認で削除・キャンセル）、オートコンプリート、footer の専用ID表示。

## 仕様に関わる判断（PR に残す理由）
- 専用IDは 6 桁まで（`MAX_SHORT_ID`）。17 桁以上はメッセージ ID として先に照合するため、桁数で判別できます。
- 専用IDは削除後に空いた最大番号を使い回し得ますが、既存パネルと重複はしません（DB の一意索引で担保）。
- `edit` は保存時に全ロールを実行者・Bot の階層でも再検証するため、自分より上のロールを含むパネルはタイトルだけの変更でも拒否されます（古い設定をそのまま残さないため）。その場合は上位の実行者に依頼するか、ロールを入れ替えてください。
