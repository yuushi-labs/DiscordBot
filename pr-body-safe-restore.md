## 概要

`yuushi-labs/DiscordBot` のサーバー構成バックアップ、**第 3 段階「安全モード復元（`/backup restore <id>`）」** を実装しました。シロ・ゆうしと合意した「超厳格な権限・二段階確認・排他制御」「既存は一切消さない安全モード」「再実行で冪等」を満たしています。

## 変更内容

### 1. 権限・二段階確認・排他制御

- **サーバーオーナー（`guild.owner_id`）限定**。`manage_guild` や `administrator` では実行できません（`guild_owner_only("復元")` ＋ コマンド本体・Button・Modal の各段階で再検証）。
- **同一ギルド限定**: `get_snapshot()` の `guild_id` と payload の `guild.id` を照合（`ensure_same_guild`）。
- **確認フロー**:
  1. `/backup restore <id>` は第 2 段階の `build_preview()` の差分プレビューを出し、「復元を確認する」／「キャンセル」Button を付ける（永続 View・実行者は毎回 `guild.owner_id` で検証・**10 分で失効**。View 自体は `timeout=None` のままなので再起動でボタンが死にません）。
  2. Button を押すと**バックアップ ID の手入力 Modal**（`backup:restore:id`）が開き、入力値が `<id>` と一致したときだけ進みます。
  3. Modal 送信後、**実行直前に「まだサーバーオーナーか」「まだ同一ギルドか」「確認が期限内か」を再検証**し、さらに**ギルドごとの `asyncio.Lock`** を取得して二重復元を防ぎます（`view_state.claim()` で同じ確認の二重送信も防止）。
- **監査ログ**: 監査ログが ON なら `backup_restore` に、誰が・いつ・どのバックアップ ID を復元したか（作成・更新・権限上書き・位置調整・失敗件数と失敗項目・スキップ・剥離）を記録し、管理ログが ON なら通知します。

### 2. 安全モード復元の挙動

- **既存チャンネル・既存ロールは絶対に削除しません**（`delete()` を呼ばない）。不足分だけを新規作成し、同一ギルド内で ID が一致する既存のものだけを更新します（名前・色・位置・権限・`topic`・`slowmode_delay`・`nsfw`・`bitrate`・`user_limit`・上書き）。
- **実行順序**: ロール → カテゴリ → チャンネル → 権限上書き → 位置調整。新規チャンネルは権限上書きを**同じ作成リクエスト**で付け（作った直後に公開される瞬間を作らない）、既存チャンネルへの上書きは `set_permissions()` で 1 件ずつ適用します（バックアップに無い上書きは削除しない）。
- **実行内容はプレビューと同じ計算**: `build_preview()` が `BackupPreview.plan`（`RestorePlan`）に適用内容を返し、Cog の `apply_restore_plan()` がそのまま実行します。`/backup preview` の表示と実際に変わる内容がずれません。
- **安全制御（第 2 弾のプレビューと完全一致）**: `managed` ロール、Bot の最上位以上／実行者より上のロールはスキップ。`@everyone` は権限を強める方向（`allow` 追加・`deny` 解除）には復元しない。`DANGEROUS_ROLE_PERMISSIONS` は新規/更新ロールとチャンネル上書き `allow` 側の両方から剥離し、権限名つきで報告。メンバー個別のチャンネル上書きは復元せずスキップ報告。
- **部分失敗と冪等な再実行**: 1 件失敗しても他を続行し、何が成功・失敗・スキップされたかを報告。復元で作ったロール・チャンネルは Discord 側の ID が変わるため、`backup_restore_links`（スキーマ **v20**）に対応を残し、再実行（と `/backup preview`）ではバックアップ上の ID を実際の ID に読み替えて「既存」として更新します（同じ名前で二重に作らない）。失敗した分だけが次の差分になります。
- メッセージ履歴・メンバーへのロール付与・BAN・招待・Webhook・絵文字は復元対象外（従来どおり明記）。

## 追加・変更したコマンド

| コマンド | 変更 |
| --- | --- |
| `/backup restore <backup_id>` | **新規**。ハイブリッド・**サーバーオーナー限定**。安全モード復元（プレビュー → 確認 Button → ID 入力 Modal → 実行） |

新しい永続 View は `BackupRestoreView`（`backup:restore:confirm` / `backup:restore:cancel`）と、その Modal の入力欄 `backup:restore:id`。`cog_load()` で `add_view()` に登録しています。

## カタログ更新

- `cogs/README.md`: `cogs/backup.py` の説明・依存・コマンド表（`/backup restore`）・永続 View 表（`backup:restore:*`）・安全モード復元の備考を更新。
- `services/README.md`: `services/backup.py` の説明、`backup_restore_links` テーブル、`RestorePlan` とリンク関数を追記（スキーマ v20・43 テーブル）。
- `SPEC.md` 9.15: 第 3 段階を「実装済み」に更新し、確認フロー・実行順序・冪等性・監査を明記。決定履歴にも追記。

## 動作確認（テスト）

`ruff check .` / `ruff format --check .` クリーン、`pytest` 全パス。

`tests/test_backup_restore.py`（新規）で次を検証しています。

- オーナー以外（`administrator` 含む）の実行拒否（コマンドの decorator＋Button の押下検証）
- Modal の ID 不一致拒否・期限切れ拒否・送信直前のオーナー移譲拒否
- 同じギルドでの二重実行ロック（実行中の 2 件目を拒否し、確認は pending に戻る）
- 不足分の作成＋ID 一致分の更新（既存チャンネル/ロールは削除されない）
- 危険権限の剥離（ロール＆チャンネル上書き `allow` 側）、`managed`・上位ロール・`@everyone` 強化・メンバー個別上書きのスキップ
- 部分失敗時のレポート＆再実行による冪等な続きの復元（3 回目のプレビューは差分なし）
- 監査記録 `backup_restore` の内容（実行者・バックアップ ID・件数）

## 仕様上の判断（PR に残す理由）

- **確認のタイムアウト**: AGENTS の「後から押される UI に `timeout` 付き View を使わない」と、今回の「タイムアウト付きの確認」を両立させるため、View は `timeout=None` の永続 View のまま、`view_states` の `expires_at`（10 分）で**論理的に失効**させています。
- **新規チャンネルの権限上書き**: 仕様の実行順序は「… → 権限上書き適用 → 位置調整」ですが、新規作成だけは作成と同じリクエストで上書きを付けています（非公開チャンネルが一瞬公開される穴を作らないため）。既存チャンネルは仕様どおり作成・更新の後にまとめて適用します。
- **スキーマ v20**: 冪等な再実行のため `backup_restore_links` を追加しました。対応が無いと、再実行のたびに同じ名前のロール・チャンネルを二重に作ってしまいます。
