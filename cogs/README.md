# cogs/ — Cogs 機能・コマンド一覧カタログ

**このリポジトリの Cogs 構成をひと目で分かるようにするカタログです。**

> 第 1 弾実装（コア土台・オーナー Cog・`/setup`・管理・荒らし対策）に合わせて更新済み。`cogs/` を変更したら、**同一コミット / PR 内で**このファイルを更新してください（[`../AGENTS.md`](../AGENTS.md) 第 2 章・厳守）。

## 目的

- 「どのファイルに、どの機能が、どのコマンドとして入っているか」を常に正確に保つ。
- 新しい機能を足す人が、既存のコマンドや `custom_id` と衝突しないかを確認できるようにする。
- 永続 View を持つ Cog（再起動後もボタンが動くもの）を把握できるようにする。

## 更新ルール

1. `cogs/` 配下のファイル・コマンド・永続 View を**追加・変更・削除**したら、**同一コミット / PR 内で**このファイルを更新する。
2. ファイルを追加したら「一覧表」に行を足し、「Cog 詳細」にセクションを作る。
3. コマンドを追加・改名・削除したら、「所属コマンド」欄と Cog 詳細の「コマンド」表を両方直す。
4. 永続 View の `custom_id` を変えたら、「永続View」欄と Cog 詳細の「永続 View」表を直し、移行手順を PR に書く。

---

## 一覧表

| ファイルパス | 機能概要 | 所属コマンド（ハイブリッド・オーナー専用含む） | 永続View | 備考 |
| --- | --- | --- | --- | --- |
| `cogs/ui.py` | 共通 UI ヘルパー（Embed ビルダー・権限チェック・理由の保存/表示） | なし | なし | Cog ではない共通モジュール。Embed の色分け・切り詰め・`moderator_only` / `ensure_moderator` / `ensure_action`（操作別権限）/ `ensure_setup_operator` / `store_reason` / `display_reason` を提供 |
| `cogs/owner.py` | オーナー専用: Cog のロード / アンロード / リロード・同期 | `/cog list` `/cog load` `/cog unload` `/cog reload` `/sync`（`@commands.is_owner()`） | なし | 依存: discord.py の extension API |
| `cogs/help.py` | コマンド一覧を Embed で表示 | `/help` | なし | 既定 `help` は `help_command=None` で無効化済み |
| `cogs/setup.py` | `/setup` 日本語ウィザード（Step 1〜4）と完了ダッシュボード | `/setup` | あり（ウィザード各ステップ・ダッシュボード・数値詳細 Modal） | 依存: `services/guild_settings`・`services/setup_sessions`・`services/backup` |
| `cogs/admin.py` | 管理: モデレーション・履歴・監査ログ・構成バックアップ | `/warn` `/timeout` `/kick` `/ban` `/unban` `/purge` `/slowmode` `/lock` `/unlock` `/history` `/backup` | あり（BAN / Kick / purge / lock の確認 Button・理由 Modal） | 依存: `services/moderation`・`services/view_state`・`services/backup` |
| `cogs/antiraid.py` | 荒らし対策: Heat 式アンチスパム・JoinGate・`/panic`・Anti-Nuke | `/panic on` `/panic off` `/antiraid status` | あり（検知ログの誤検知解除 Button・緊急ロックダウン確認/解除パネル） | 依存: `services/heat`・`antispam`・`raid`・`antinuke`・`detections`・`lockdown`・`view_state` |

- すべてのユーザー向けコマンドはハイブリッド（`/`・`.!`・`@Bot`）で実装している。プレフィックスは **`.!` の 2 文字**。
- `cogs/` には DB 操作・判定ロジックを書かず、`services/` の関数を呼ぶだけにしている。

---

## Cog 詳細

## cogs/ui.py — 共通 UI ヘルパー

- **機能概要**: Embed ビルダー（成功 = 緑 / 注意 = 黄 / エラー = 赤 / 情報 = 青）と切り詰め、権限チェックを提供する。Cog ではない。
- **ロード方法**: 各 Cog が `from cogs.ui import ...` で利用する（Cog としてロードしない）。
- **依存**: `services/guild_settings`（管理者/Mod ロール判定）、discord.py。
- **コマンド / 永続 View**: なし。

## cogs/owner.py — オーナー専用

- **機能概要**: Cog の個別ロード・アンロード・リロードと、スラッシュコマンドの同期。
- **ロード方法**: 常時ロード。
- **依存**: discord.py の extension API、`services/database`（間接）。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/cog list` | ハイブリッド（`/`・`.!`） | Bot オーナー | ロード中の Cog 一覧を Embed で表示 | なし |
| `/cog load` | ハイブリッド | Bot オーナー | 指定 Cog をロード | `name`（必須） |
| `/cog unload` | ハイブリッド | Bot オーナー | 指定 Cog をアンロード | `name`（必須） |
| `/cog reload` | ハイブリッド | Bot オーナー | 指定 Cog をリロード | `name`（必須） |
| `/sync` | ハイブリッド | Bot オーナー | `DEV_GUILD_ID` があればギルド同期、続けてグローバル同期 | なし |

- 権限はすべて `@commands.is_owner()`。`has_permissions` では代替していない。

### 永続 View

なし。

## cogs/help.py — ヘルプ

- **機能概要**: ロード中のハイブリッドコマンドを Cog ごとに Embed で一覧表示する。
- **ロード方法**: 常時ロード。
- **依存**: なし。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/help` | ハイブリッド | 全員 | コマンド一覧を表示 | なし |

### 永続 View

なし。

## cogs/setup.py — `/setup` ウィザード

- **機能概要**: 1 つの Embed を編集して Step 1〜4 → 完了ダッシュボードへ進む日本語ウィザード。進行状態は `message.id` をキーに `setup_sessions` へ保存し、再起動後も続きから再開できる。2 回目以降はダッシュボードを直接表示する。
- **ロード方法**: 常時ロード。`cog_load()` で全 View を `bot.add_view()` に登録する。
- **依存**: `services/guild_settings`・`services/setup_sessions`・`services/backup`・`services/tuning`。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/setup` | ハイブリッド | サーバー管理（`manage_guild`） | 未設定ならウィザード、設定済みならダッシュボードを表示 | なし |

### 永続 View

| `custom_id` | 種類 | 対象メッセージの持ち方 | 説明 |
| --- | --- | --- | --- |
| `setup:preset:relaxed` | Button | `message.id` → `setup_sessions` | プリセット「ゆるめ」を選択 |
| `setup:preset:standard` | Button | `message.id` → `setup_sessions` | プリセット「標準」を選択 |
| `setup:preset:strict` | Button | `message.id` → `setup_sessions` | プリセット「厳格」を選択 |
| `setup:dryrun:toggle` | Button | `message.id` → `setup_sessions` | ドライラン ON/OFF を切替 |
| `setup:preset:next` | Button | `message.id` → `setup_sessions` | Step 1 → Step 2 |
| `setup:log:select` | ChannelSelect | `message.id` → `setup_sessions` | ログチャンネルを選択（テキスト限定） |
| `setup:log:create` | Button | `message.id` → `setup_sessions` | `#mod-log` を自動作成して設定 |
| `setup:log:back` | Button | `message.id` → `setup_sessions` | Step 2 → Step 1 |
| `setup:log:next` | Button | `message.id` → `setup_sessions` | Step 2 → Step 3 |
| `setup:role:admin` | RoleSelect | `message.id` → `setup_sessions` | 管理者/Mod ロールを選択 |
| `setup:role:exempt` | RoleSelect | `message.id` → `setup_sessions` | 除外ロールを選択（空可） |
| `setup:roles:back` | Button | `message.id` → `setup_sessions` | Step 3 → Step 2 |
| `setup:roles:next` | Button | `message.id` → `setup_sessions` | Step 3 → Step 4 |
| `setup:role:quarantine` | RoleSelect | `message.id` → `setup_sessions` | 隔離ロールを選択（任意） |
| `setup:quarantine:create` | Button | `message.id` → `setup_sessions` | 隔離ロールを自動作成 |
| `setup:quarantine:back` | Button | `message.id` → `setup_sessions` | Step 4 → Step 3 |
| `setup:quarantine:skip` | Button | `message.id` → `setup_sessions` | 隔離ロールをスキップして完了 |
| `setup:quarantine:finish` | Button | `message.id` → `setup_sessions` | 設定を保存してダッシュボードへ |
| `setup:dashboard:numbers` | Button | なし（都度取得） | 数値詳細 Modal を開く |
| `setup:dashboard:backup` | Button | なし | 構成スナップショットを即時保存 |
| `setup:dashboard:preset` | Button | `message.id` → `setup_sessions` | プリセット変更（Step 1 を再表示） |
| `setup:dashboard:log` | Button | `message.id` → `setup_sessions` | ログ CH 変更（Step 2 を再表示） |
| `setup:dashboard:roles` | Button | `message.id` → `setup_sessions` | ロール変更（Step 3 を再表示） |
| `setup:dashboard:quarantine` | Button | `message.id` → `setup_sessions` | 隔離ロール変更（Step 4 を再表示） |
| `setup:dashboard:restart` | Button | `message.id` → `setup_sessions` | 最初からやり直す |
| `setup:numbers:modal` | Modal（永続ではない） | なし | Heat 配点・減衰・しきい値の上書き |

- ウィザード／ダッシュボードの Button・Select は押下のたびに `ensure_setup_operator`（`manage_guild` 以上、または設定済みの管理者/Mod ロール）で権限を検証する。
- ダッシュボードから項目を開いた場合は「編集モード」になり、「次へ」でその項目だけを保存してダッシュボードへ戻る（下書きの未変更値で他の項目を上書きしない）。
- 数値詳細 Modal は個数・有限性・非負・しきい値の昇順を検証し、不正値なら保存せず既存設定を維持する。
- `/setup` の初回は View なしで送信し、セッション保存後に View を付ける（操作と状態のずれを防ぐ）。チャンネル／ロール作成の前には `defer` する。

## cogs/admin.py — 管理

- **機能概要**: モデレーション（警告・タイムアウト・キック・BAN・BAN 解除・一括削除・低速モード・ロック）、履歴照会、監査ログ（メッセージ削除/編集・参加/退出・チャンネル/ロール変更）、構成バックアップ。
- **ロード方法**: 常時ロード。`cog_load()` で確認 View を `bot.add_view()` に登録する。
- **依存**: `services/moderation`・`services/view_state`・`services/backup`・`services/guild_settings`・`services/tuning`。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/warn` | ハイブリッド | 管理者/Mod ロール or `manage_guild`/`administrator` | 警告を記録し本人へ DM 通知 | `member`（必須）, `reason`（任意） |
| `/timeout` | ハイブリッド | 管理者/Mod ロール＋Bot `moderate_members` | タイムアウトを付与（28 日上限にクランプ） | `member`（必須）, `minutes`（必須）, `reason`（任意） |
| `/kick` | ハイブリッド | `kick_members`＋Bot 権限 | 確認 Button 付きキック | `member`（必須）, `reason`（任意） |
| `/ban` | ハイブリッド | `ban_members`＋Bot 権限 | 確認 Button 付き BAN | `member`（必須）, `reason`（任意） |
| `/unban` | ハイブリッド | `ban_members`＋Bot 権限 | BAN 解除 | `user`（必須）, `reason`（任意） |
| `/purge` | ハイブリッド | `manage_messages`＋Bot 権限 | 確認 Button 付き一括削除（最大 100 件） | `count`（必須）, `member`（任意） |
| `/slowmode` | ハイブリッド | `manage_channels`＋Bot 権限 | 低速モード設定（0〜21600 秒） | `seconds`（必須）, `channel`（任意） |
| `/lock` | ハイブリッド | `manage_channels`＋Bot 権限 | 確認 Button 付きロック | `channel`（任意） |
| `/unlock` | ハイブリッド | `manage_channels`＋Bot 権限 | ロック解除 | `channel`（任意） |
| `/history` | ハイブリッド | 管理者/Mod ロール or `manage_guild`/`administrator` | メンバーの処罰履歴を表示 | `member`（必須） |
| `/backup` | ハイブリッド | `manage_guild` | チャンネル・ロール・権限のスナップショットを保存 | なし |

- 破壊的操作は確認 Button を出し、理由は Modal でも入力できる。実行時はコマンドと同じ操作別の Discord 権限（BAN = `ban_members` / Kick = `kick_members` / 一括削除 = `manage_messages` / ロック = `manage_channels`）を `ensure_action` で再検証する。
- 確認状態は `view_states` の `payload.status` を `pending` → `executing` / `canceled` へ原子的に遷移させ、実行とキャンセルを排他する。失敗時は `pending` に戻して再試行できる。実行中のまま残った確認（プロセス停止など）は起動時に `interrupted`（結果不明）へ移し、二重処置せず「結果を確認してください」と案内する。状態の確保より先に `defer()` する（`defer` の失敗で `executing` を残さない）。
- 理由はエスケープせず保存し、Embed 表示時だけ `display_reason` でエスケープする。理由を Modal で変えたときは確認 Embed も更新する。
- `/purge` は確認メッセージより前の投稿だけを対象にし、`member` 省略時も全メッセージを削除する（`check` を常に呼べる関数にする）。1 件ずつ削除して削除済み件数を `view_states` に保存し、途中で失敗しても再試行で確認した件数を超えて削除しない。履歴の検索は `PURGE_SCAN_LIMIT` 件で打ち切り、打ち切ったことを結果に表示する。
- `/lock`・`/unlock`・`/panic` は `@everyone` の既存上書きを保ち、`send_messages` だけを変更／復元する。
- BAN・Kick の成功時もログチャンネルへ理由付きの処罰ログを送る。`cog_unload()` では確認 View を `stop()` する。
- `/warn` は履歴の保存自体が主処理なので、保存に失敗したときは DM も成功表示もせず、保存失敗と再試行を案内する。

### 永続 View

| `custom_id` | 種類 | 対象メッセージの持ち方 | 説明 |
| --- | --- | --- | --- |
| `admin:ban:execute` | Button | `message.id` → `view_states`（kind `ban_confirm`） | BAN を実行 |
| `admin:ban:reason` | Button | `message.id` → `view_states` | 理由入力 Modal を開く |
| `admin:ban:cancel` | Button | `message.id` → `view_states` | BAN をキャンセル |
| `admin:kick:execute` | Button | `message.id` → `view_states`（kind `kick_confirm`） | キックを実行 |
| `admin:kick:reason` | Button | `message.id` → `view_states` | 理由入力 Modal を開く |
| `admin:kick:cancel` | Button | `message.id` → `view_states` | キックをキャンセル |
| `admin:purge:execute` | Button | `message.id` → `view_states`（kind `purge_confirm`） | 一括削除を実行 |
| `admin:purge:cancel` | Button | `message.id` → `view_states` | 一括削除をキャンセル |
| `admin:lock:execute` | Button | `message.id` → `view_states`（kind `lock_confirm`） | ロックを実行 |
| `admin:lock:cancel` | Button | `message.id` → `view_states` | ロックをキャンセル |
| `admin:reason:modal` | Modal（永続ではない） | `message.id` をインスタンスで保持 | BAN / キックの理由入力 |

### 備考

- 監査ログの出力先は `/setup` Step 2 で設定した `log_channel_id` と共通。未設定なら何も送らない。
- チャンネル作成・削除に加え、チャンネル変更（名前・トピック・カテゴリ・位置・低速モード・NSFW）とロール作成・削除・変更（名前・色・権限）も記録する。

## cogs/antiraid.py — 荒らし対策

- **機能概要**: Heat 式アンチスパム（連投・類似文・大量メンション・絵文字過多・招待/リンク）、JoinGate（新規アカウント・アイコン未設定・不審名）、`/panic` 緊急ロックダウン、Anti-Nuke（監査ログ検知→権限剥奪→オーナー DM）。
- **ロード方法**: 常時ロード。`cog_load()` で確認 View を `bot.add_view()` に登録し、実行中のまま残った確認を `interrupted` へ移す。
- **依存**: `services/heat`・`services/antispam`・`services/raid`・`services/antinuke`・`services/detections`・`services/lockdown`・`services/view_state`・`services/moderation`・`services/guild_settings`・`services/tuning`。

### コマンド

| コマンド | 種別 | 権限 | 説明 | 主な引数 |
| --- | --- | --- | --- | --- |
| `/panic on` | ハイブリッド | `manage_guild`＋Bot `manage_channels` | 確認 Button を出し、承認後に全テキストチャンネルで `@everyone` の送信を停止 | なし |
| `/panic off` | ハイブリッド | `manage_guild`＋Bot `manage_channels` | ロックダウンを解除して権限を復元 | なし |
| `/antiraid status` | ハイブリッド | 管理者/Mod ロール or `manage_guild`/`administrator` | 設定と最近の検知を表示 | なし |

### 永続 View

| `custom_id` | 種類 | 対象メッセージの持ち方 | 説明 |
| --- | --- | --- | --- |
| `antiraid:alert:release` | Button | `message.id` → `view_states`（kind `detection_alert`） | 誤検知として解除（処置の解除に全部成功したときだけ `released_at` を記録し、残留 Heat もリセット） |
| `antiraid:panic:confirm` | Button | `message.id` → `view_states`（kind `panic_confirm`） | 確認後に緊急ロックダウンを開始（復旧情報を先に永続化）。元の権限の取得からロック完了まで `lockdown.guild_lock()` で解除と排他 |
| `antiraid:panic:abort` | Button | `message.id` → `view_states`（kind `panic_confirm`） | 緊急ロックダウンを中止 |
| `antiraid:panic:off` | Button | `message.id` → `view_states`（kind `panic_panel`）＋`lockdowns` | 緊急ロックダウンを解除（失敗したチャンネルは再試行用に保持。解除はギルド単位で排他し、開始時刻の世代が一致する行だけを更新） |

### 備考

- ドライラン中は検知・スコア計算・記録のみ行い、実際の処罰（削除・タイムアウト・隔離・Kick・BAN・権限剥奪）は行わない。
- Anti-Nuke は検知時にオーナーへ DM（失敗時はログチャンネル）で通知する。検知対象はチャンネル/ロールの削除・大量作成、BAN/Kick、メンバー/既存ロールへの管理者権限付与。他の Bot も除外せず検知する（自分自身のみ除外）。通知は実際の処置結果（成功・部分成功・失敗）を表示する。
- 自動処置が成功した場合は `punishments` へ履歴を残す。初回違反で BAN まで飛ばず、手前の段階の実績がある場合だけ BAN する。
- 自サーバーの招待リンクはスパム判定から除外する（招待コードは 5 分キャッシュ）。
- 隔離は隔離ロールの付与だけでなく、各テキストチャンネルに当該ロールの拒否上書きを設定する。
- 連投・類似文の判定履歴はプロセス内メモリで保持する（永続 View の状態ではない）。

---

## 命名・衝突防止メモ

- 永続 View の `custom_id` は `機能:操作[:識別子]` の形式（英小文字・アンダースコアのみ、動的な値や数字は埋め込まない）。ステップごとに別 ID を割り当て、`custom_id` の重複を防いでいる。
- Cog から DB やコアロジックを直接触らず、`services/` の関数を呼ぶ（[`../AGENTS.md`](../AGENTS.md) 第 1 章。[`../services/README.md`](../services/README.md)）。
- 同じ `custom_id` を 2 か所で使うと、後から登録した View が優先され、ボタンが意図しない動作になる。`tests/test_structure.py` が重複・命名・カタログ記載を機械的に検査する。
- 永続 Button の状態（対象ユーザー・実行した処置・解除済みかどうかなど）は `message.id` をキーに SQLite から引く（[`../SPEC.md`](../SPEC.md) 第 6 章）。
