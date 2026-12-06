# 第 1 弾実装の範囲と受け入れ条件

このファイルは、OpenHands にそのまま渡せるように **SPEC の決定事項を実装単位に落とし、未決定事項を分離**したもの。
上位の正本は [`../../../SPEC.md`](../../../../SPEC.md) と [`../../../AGENTS.md`](../../../../AGENTS.md)。ここに書いた「暫定案」は決定ではない。**決定が下りるまで 1 か所にまとめて実装し、PR 本文で確認を求める**（SPEC 本文を勝手に書き換えない）。

## 1. 第 1 弾のゴール

Raspberry Pi 4B 上で常時稼働でき、次の 5 つが動く状態にする。

1. **コア土台** — `main.py`（起動・Cog 列挙・`setup_hook`）、`config/`、SQLite（WAL）接続、`services/` の雛形
2. **オーナー Cog** — `/cog load|unload|reload|list`、`/sync`（`@commands.is_owner()`）
3. **`/setup`** — SPEC 9.5 のウィザード（Step 1〜4 ＋ 完了ダッシュボード、永続 View、`message.id` キーの進行状態）
4. **管理** — SPEC 9.2 のモデレーション（`/warn` `/timeout` `/kick` `/ban` `/unban` `/purge` `/slowmode` `/lock`・解除、履歴照会、監査ログ、構成バックアップ）
5. **荒らし対策** — SPEC 9.3 のアンチスパム（Heat 式）・アンチレイド（JoinGate / `/panic`）・アンチ Nuke（監査ログ検知・権限剥奪・オーナー通知）

さらに **pytest 一式（`services/` の単体テスト＋規約のガードレール）が全パス**し、`cogs/README.md` / `services/README.md` が実装と一致していること。

## 2. 成果物（ファイルと責務）

| パス | 責務 | 主な SPEC |
| --- | --- | --- |
| `main.py` | Bot 起動、`when_mentioned_or(".!")`、Intents、`setup_hook`、永続 View 登録、エラーハンドラ | 第 2・4・6 章 |
| `config/settings.py` | 環境変数（`DISCORD_TOKEN` / `DB_PATH` / `LOG_LEVEL` / `DEV_GUILD_ID`） | 第 2 章 |
| `requirements.txt` / `requirements-dev.txt` / `pyproject.toml` / `.env.example` | 依存・pytest・ruff 設定 | 第 11 章 #9 |
| `services/database.py` | 接続、`PRAGMA journal_mode=WAL` / `busy_timeout=5000` / `foreign_keys=ON`、マイグレーション、トランザクション | 第 2・11 章 #5 |
| `services/guild_settings.py` | ギルド設定（プリセット・ドライラン・ログ CH・管理者/Mod ロール・除外ロール・隔離ロール） | 9.4・9.5 |
| `services/heat.py` | Heat の加算・減衰・段階決定・プリセットしきい値 | 9.3・11 章 #1 |
| `services/antispam.py` | メッセージ 1 件の検知シグナル（連投・類似・メンション・絵文字・招待リンク）— 純粋関数 | 9.3 |
| `services/raid.py` | 参加急増の判定（時間窓の参加数）、JoinGate の条件判定 — 純粋関数 | 9.3 |
| `services/antinuke.py` | 監査ログエントリの危険判定（大量削除・大量 BAN・管理者付与）— 純粋関数 | 9.3 |
| `services/moderation.py` | 警告・処罰履歴の記録/照会、`message_id` 紐付け | 9.2 |
| `services/detections.py` | 検知ログの記録、誤検知解除の記録（一度きり） | 9.1-4・9.3 |
| `services/setup_sessions.py` | ウィザード進行状態（`message_id` キー、JSON ドラフト） | 9.5 |
| `services/view_state.py` | 永続 View の状態（`message_id` キー、種別＋JSON） | 第 6 章 |
| `services/backup.py` | チャンネル・ロール・権限のスナップショット保存 | 9.2 |
| `cogs/ui.py` | Embed ビルダー（色・切り詰め）、権限ヘルパー（`moderator_only` / `ensure_moderator`） | 第 5 章 |
| `cogs/owner.py` | オーナー専用コマンド | 第 7 章 |
| `cogs/setup.py` | `/setup` ウィザードとダッシュボード（永続 View） | 9.5 |
| `cogs/help.py`（推奨） | `/help`（ハイブリッド）。既定 `help` はハイブリッドでないため `help_command=None` にし、一覧を Embed で返す | 第 4・5 章 |
| `cogs/admin.py` | モデレーションコマンド、確認 Button、履歴、監査ログ、バックアップ | 9.2 |
| `cogs/antiraid.py` | アンチスパムのイベント処理、検知ログ＋解除 Button、`/panic`、JoinGate、Anti-Nuke | 9.3 |
| `tests/` | `services/` 単体テスト、`tests/test_structure.py`（規約ガード） | 第 11 章 #9 |
| `cogs/README.md` / `services/README.md` | 一覧表・詳細・`custom_id`・テーブル対応を実装に合わせて更新 | 第 8 章 |

`cogs/ui.py` は Cog ではない共通モジュール。`cogs/README.md` の一覧表に「共通 UI ヘルパー（コマンドなし・永続 View なし）」として載せる。

## 3. 実装順序（4 フェーズ）

各フェーズの最後に `python -m pytest -q` を通し、コミットを分ける。PR は 1 本でも、レビューはフェーズ単位で追えるようにする。

### フェーズ A: コア土台

1. `config/settings.py`、`requirements*.txt`、`.env.example`、`pyproject.toml`
2. `services/database.py`（スキーマ v1・WAL・トランザクション）
3. `cogs/ui.py`（Embed・権限）
4. `main.py`（`DiscordBot`、`setup_hook`、`on_command_error` / `tree.on_error`）
5. `tests/conftest.py`、`tests/test_guild_settings.py`（WAL・`busy_timeout`・schema_version）、`tests/test_structure.py`

完了条件: Bot が起動し、DB ファイルと `-wal` / `-shm` ができ、`pytest` が通る。コマンドはまだ 0 件でよい（`INITIAL_COGS` は空でも可）。

### フェーズ B: オーナー Cog と `/setup`

1. `cogs/owner.py`（`/cog list|load|unload|reload`、`/sync`）
2. `services/setup_sessions.py`、`cogs/setup.py`、`cogs/help.py`（任意）
3. Step 1（プリセット・ドライラン）→ Step 2（`ChannelSelect`・`#mod-log` 自動作成）→ Step 3（`RoleSelect` × 2）→ Step 4（隔離ロール・スキップ）→ 完了ダッシュボード
4. 2 回目以降の `/setup` はダッシュボードを直接表示

完了条件: `/setup` と `.!setup` の両方で同じウィザードが開き、Bot 再起動後もボタン・Select が動き、進行状態が続きから再開できる。`/cog reload setup` で壊れない。

### フェーズ C: 管理

1. `services/moderation.py`、`services/view_state.py`、`services/backup.py`
2. `/warn` `/timeout` `/kick` `/ban` `/unban` `/purge` `/slowmode` `/lock`（＋`/unlock`）、履歴照会
3. BAN / Kick / purge / lock の確認 Button、理由の Modal、実行者権限の再検証
4. 監査ログ（削除・編集・参加・退出・処罰・CH/ロール変更）をログチャンネルへ Embed
5. `💾 今すぐ構成バックアップ`

完了条件: 各コマンドが `/`・`.!` で動き、失敗時は日本語の赤 Embed。確認 Button は再起動後も動く。履歴が `message_id` で処罰と紐づく。

### フェーズ D: 荒らし対策

1. `services/heat.py`、`services/antispam.py`（純粋関数＋テスト）
2. `services/detections.py`、`cogs/antiraid.py` の `on_message` 検知、ドライラン分岐、検知ログ＋「誤検知として解除」Button
3. `services/raid.py`（JoinGate）と `on_member_join`、`/panic on|off`
4. `services/antinuke.py` と `on_audit_log_entry_create`（`intents.moderation` は `Intents.default()` に含まれる。`view_audit_log` 権限が必要）
5. プリセット（ゆるめ / 標準 / 厳格）の適用

完了条件: 招待リンク・`@everyone`・絵文字過多のテストメッセージで検知ログが出る。ドライラン中は処罰されない。解除 Button でタイムアウトが外れ、`released_at` が 1 度だけ入る。`/panic on` で `@everyone` の送信が止まり、`/panic off` で戻る。

## 4. 受け入れ条件（チェックリスト）

| # | 条件 | 確認方法 |
| --- | --- | --- |
| 1 | 全コマンドがハイブリッド（`/`・`.!`・`@Bot`） | `tests/test_structure.py::test_all_commands_are_hybrid` ＋ 実機で `. !` 実行 |
| 2 | 説明・引数説明が日本語 | 構造テスト＋Discord のコマンド一覧表示 |
| 3 | 永続 View が `timeout=None`・固定 `custom_id`・`add_view` 済み | 構造テスト＋Bot 再起動後にボタンを押す |
| 4 | 進行状態・対象・検知が `message.id` キーで SQLite に残る | 再起動後の `/setup` 続行、BAN 確認、解除 Button |
| 5 | 永続 View の押下ごとに権限検証 | 権限の無いアカウントで押して ephemeral の赤 Embed |
| 6 | `services/` に `discord` import が無い | `test_services_layer_has_no_discord_import` |
| 7 | WAL・`busy_timeout=5000`・`foreign_keys=ON` | `PRAGMA` の値をテストで確認 |
| 8 | 秘密情報が無い（`.env` は未コミット） | `test_no_hardcoded_token` ＋ `git status` |
| 9 | カタログが実装と一致 | `cogs/README.md` / `services/README.md` を目視＋PR 本文に記載 |
| 10 | `pytest -q` 全パス、`ruff check .` クリーン | CI / ローカル |
| 11 | SPEC 第 11 章を勝手に確定していない | `git diff SPEC.md` が空、暫定値は 1 か所に集約 |

## 5. 実装前に決めるべきこと（SPEC 第 11 章）

以下は第 1 弾でも値・仕様が必要になる。**暫定案を置いて実装を進め、PR で決定を求める**（決定したら SPEC 第 12 章の決定履歴へ追記する）。

| SPEC # | 項目 | 第 1 弾で必要な理由 | 暫定案（未決定） |
| --- | --- | --- | --- |
| 1 | プリセットの数値 | Heat の加算・段階処置・`/setup` のプリセット表示 | 重み: 招待リンク 5 / `@everyone` 4 / 大量メンション 3 / 絵文字過多 2 / 通常リンク 1。減衰 1.0/分。しきい値（標準）: 削除 4・警告 7・タイムアウト 12・隔離 18・Kick 26・BAN 34。ゆるめは約 1.5 倍、厳格は約 0.65 倍。**`services/heat.py` の 1 か所にまとめる** |
| 2 | コマンドの引数・権限 | コマンド実装そのもの | `warn(member, reason?)`, `timeout(member, minutes, reason?)`, `kick(member, reason?)`, `ban(member, reason?)`, `unban(user_id, reason?)`, `purge(count, member?)`, `slowmode(seconds)`, `lock(channel?)` / `unlock(channel?)`, `history(member)`。すべて `guild_only`。`warn`/`history` は管理者/Mod ロール、`ban`/`kick`/`purge`/`lock` は Discord 権限（`ban_members` / `kick_members` / `manage_messages` / `manage_channels`）＋ Bot 側権限 |
| 3 | ドライランの既定 | 初回 `/setup` の初期値 | 既定 ON（導入直後は誤検知確認を優先）。`/setup` Step 1 で切替 |
| 4 | ホワイトリスト / 除外 | 検知の誤爆防止 | 第 1 弾は**ロール単位の除外のみ**（9.5 Step 3）。ユーザー / チャンネル / 他 Bot 単位は第 2 弾 |
| 5 | テーブル設計・バックアップ | すべての永続化 | `references/discord-py-patterns.md` 第 4 節のスキーマ案（`guild_settings` / `heat_state` / `punishments` / `detections` / `setup_sessions` / `view_states` / `backups` / `schema_version`）。バックアップは `VACUUM INTO` で日次 1 回・7 世代保持 |
| 6 | 権限モデル | 管理コマンドと解除 Button | 「Discord の `manage_guild` / `administrator`」または「Step 3 の管理者/Mod ロール」。Bot オーナーは Cog 管理のみ（モデレーションには関与しない） |
| 7 | ログ・通知設計 | 監査ログ・Anti-Nuke | ファイル＋コンソール（`logging`）、Discord はログチャンネル 1 本。Anti-Nuke 検知時はオーナーへ DM（失敗時はログチャンネル） |
| 9 | CI | `pytest` の自動実行 | GitHub Actions で `pytest -q` と `ruff check .`（Python 3.11 / 3.12） |
| 10 | コマンド同期 | `/sync` の仕様 | 開発中は `DEV_GUILD_ID` へギルド同期（即時）、本番はグローバル同期。`/sync` は両方を行い件数を返す |
| 11 | `custom_id` 命名 | 永続 View の衝突防止 | `機能:操作[:識別子]`。第 1 弾で使う ID: `setup:preset:relaxed|standard|strict`、`setup:dryrun:toggle`、`setup:log:create`、`setup:role:admin`、`setup:role:exempt`、`setup:role:quarantine`、`setup:wizard:next|back|finish`、`setup:dashboard:backup|restart`、`admin:ban:execute|cancel`、`admin:purge:execute|cancel`、`admin:lock:execute|cancel`、`antiraid:alert:release`、`antiraid:panel:refresh` |
| 13 | 隔離ロールの権限 | Step 4 の自動作成 | `send_messages=False` / `send_messages_in_threads=False`、閲覧は可。チャンネル個別上書きはしない（第 2 弾） |
| 14 | ウィザードの中断・再実行 | `/setup` の 2 回目 | セッションは `message.id` 単位で残し、24 時間で掃除。別の管理者が `/setup` した場合は新しいメッセージで開始し、古いセッションはそのまま（押されれば続行可） |

## 6. 第 1 弾でやらないこと

- `web/` の Web ダッシュボード（SPEC 11 #15）
- 多言語対応・i18n（SPEC 11 #12）
- ユーザー / チャンネル / 他 Bot 単位のホワイトリスト管理 UI
- Anti-Nuke の段階的処置の完全形（第 1 弾は「検知 → 実行者ロール剥奪 → オーナー通知」まで）
- 権限管理コマンド群（ロール付与・剥奪のコマンド化。ログ記録のみ）
- 監査ログの保持期間・ローテーション、DB の自動マイグレーション CLI

## 7. 手動確認（Raspberry Pi 実機）

1. `python main.py` で起動し、`application did not respond` が出ないこと
2. `. !` ではなく `.!help` 相当（`/help` を作った場合）と `/setup` の両方が動くこと。`.ban` / `!ban` では**反応しない**こと
3. `/setup` を完了 → Bot を再起動 → 完了ダッシュボードのボタンが押せること
4. ドライラン ON で招待リンクを投稿 → 検知ログだけ出て削除されないこと
5. 検知ログの「誤検知として解除」を再起動後に押せること
6. `/ban` → 確認 Button → キャンセル / 実行の両方。実行後に履歴へ出ること
7. `/panic on` → 一般ユーザーが投稿できない → `/panic off` で戻ること
8. `data/` に `discordbot.db`・`-wal`・`-shm` ができ、再起動後も設定が残ること

## 8. PR に書くこと

- 変更内容（フェーズ A〜D のどこまでか）
- 追加・変更したコマンドと `custom_id`
- `cogs/README.md` / `services/README.md` の更新内容
- 動作確認（`pytest` の結果、実機で確認した項目）
- 未決定事項に対して置いた暫定値と、決定してほしい点（SPEC 第 11 章の番号で）
