## 概要

Manus レビュー（`manus-review-20261212.md`・対象 `5887c31`）で指摘された **`[高]` 1 件＋`[中]` 2 件**を修正します。対象外の指摘（旧 OAuth トークンの平文残存・セッション鍵の一時ファイル競合・GitHub Actions の `permissions` 明示・AFK 理由の Markdown・名称「Moriq」）はこの PR には含めていません。

## 変更内容

### 1. `[高]` チケット Transcript が公開ログチャンネルに送信される

- **共通判定を 1 か所に集約**: `cogs/ui.py` に `private_log_channel_problem(channel, guild, me, *, label, leak_note)` を追加。`@everyone` が閲覧できるチャンネル、権限を確認できないチャンネル（fail-closed）、テキストチャンネル以外を拒否する。`cogs/logging.py` の `log_channel_problem()` は文言を保ったままこの関数へ委譲。
- **設定時（`/setup`）**: Step 2 のチャンネル選択で公開チャンネルを選ぶと refusing（エラー Embed・下書きにも保存しない）。`✨ #mod-log を自動作成` は同名チャンネルが既にある場合、**非公開のときだけ**再利用し、公開のままなら再利用しない。保存時（ウィザード完了・ダッシュボードの「ログCH変更」）は `_log_draft_problem()` が、**値が変わったときだけ**検証する（保存済みの公開設定で他の項目の保存は止めない）。
- **設定時（Web）**: `bot_bridge` のスナップショット（`cogs/ui.guild_validation_snapshot`）にチャンネルごとの `private` を追加し、`services/role_validation.validate_role_and_channel_fields()` が公開チャンネルを拒否。古いブリッジ（`private` なし）は送信直前の再確認で守る。
- **送信直前**: `cogs/tickets.py` の `_send_transcript()` がログチャンネルの非公開を再確認。公開に変わっていた・確認できない場合は**絶対に投稿せず**、警告ログ＋管理者（オーナー・`administrator`・管理者/Mod ロール）への DM＋チケット作成者への DM に切り替える。閉じた人には警告 Embed を返す。チケット作成・担当決定の通知（チャンネル名・作成者 ID を含む）も同じ判定を通す。

### 2. `[中]` Discord 管理権限の剥奪後も最大 60 秒認可が残る

- 状態を変えるルート（`POST` / `PUT` / `PATCH` / `DELETE`）は `guild_access(session, guild_id, fresh=True)` を包む `write_guild_access()` を通し、**キャッシュを使わず毎回 Discord へ問い合わせる**（7 ルート）。
- 権限を失った（一覧から消えた）・Discord への問い合わせに失敗したときは、そのセッションのキャッシュを**即時破棄**する。
- 読み取り（画面表示）は従来どおり最大 60 秒のキャッシュ（`permission_cache_ttl_seconds` に定数化し、docstring に明記）。
- 将来ルートが増えても漏れないよう、**AST テスト**（`test_every_state_changing_route_skips_the_permission_cache`）で `{guild_id}` を含む変更系ルートが `write_guild_access()` を通すことを検査。

### 3. `[中]` 設定 Getter が別コルーチンの未コミット値を読む

- 判断に使う設定・状態 getter を `async with db.read() as conn:` 経由に変更（未コミット＝ロールバックされ得る値を判断に使わない）: `guild_settings.get_settings` / `has_settings`、`logging.get_config` / `has_config`、`welcome.get_settings`、`levels.get_config` / `has_config` / `pending_reward_guilds`、`sticky.get_config` / `has_config`、`backup.get_config` / `due_guilds`、`role_conflicts.current_role_groups`、`detections.get`、`slowmode.get` / `due`、`setup_sessions.get`、`tickets.get_panel`、`sessions.get`、`giveaway.get`、`polls.get`、`view_state.get`、`rolepanel.get_panel` / `get_panel_by_short_id`。
- **棚卸し**: `db.conn` を直接読んでいる残りは `count_*`（件数集計）・`database.schema_version()` / `pragma()`・`info.db_latency_ms`・`sessions.resolve_secret`（起動時の鍵解決）だけで、いずれも判断には使っていない（`services/README.md` に一覧と方針を記載）。
- トランザクション内（同じタスク）から呼ばれた場合は `read()` が同じ接続を返すため、`giveaway.join` / `polls.toggle_vote` などの条件付き UPDATE 経路の挙動は変わらない。

## 追加・削除したコマンド

なし（コマンド・`custom_id` の増減なし）。

## `cogs/README.md` の更新

- `cogs/ui.py` 行に `private_log_channel_problem` とスナップショットの `private` を追記。
- `cogs/setup.py` 節に「ログチャンネルは非公開限定（選択・再利用・保存）」を追記。
- `cogs/tickets.py` 節と一覧行に「Transcript は公開チャンネルへ送らない（送信直前の再確認）」を追記。
- `services/README.md`（`db.read()` のルールと getter 一覧・棚卸し）・`web/README.md`・`SPEC.md`（9.5 Step 2 / 9.7 チケット / 9.10 権限キャッシュ・12 章の決定履歴）も同じ PR で更新。

## 動作確認したこと

- `python3 -m ruff check .` → All checks passed
- `python3 -m ruff format --check .` → 124 files already formatted
- `python3 -m pytest -q` → **1126 passed**（4 分割で実行。実行環境の `/tmp` が 128MB の tmpfs のため `TMPDIR` を作業領域へ向けて分割実行し、305 + 257 + 252 + 312 = 1126 件＝`--collect-only` の 1126 件と一致）
- 追加した回帰テスト 23 件（`tests/test_manus_security.py`）:
  - 公開チャンネル・確認不能チャンネル・Bot 権限不足を拒否する
  - 公開のログチャンネルには Transcript を添付せず、管理者 DM＋作成者 DM に切り替える（送信数 0 を確認）
  - 非公開なら従来どおり添付する
  - 設定後に公開へ変更された場合は送信しない
  - `/setup` の選択・`#mod-log` 再利用・保存時検証（未変更は素通り）
  - Web のログチャンネル検証（`private` あり＝拒否 / なし＝送信直前で守る）
  - 権限剥奪後の書き込み API・フォーム POST が 403 で拒否され、DB も変わらない
  - Discord 照会失敗時にキャッシュを捨てて再照会する
  - 変更系ルートの AST 検査
  - トランザクション保持中の `get_settings()` が待機し、ロールバックされた値を読まない
  - 設定済みログチャンネルが削除されている場合の警告、管理者 DM の重複抑止、作成者 DM も失敗したときの文面、処罰ログの公開チャンネル抑止、検証基準の一貫性（未検証値を書き戻さない）

### レビュー指摘への追加対応（`5d46690`）

- 送信直前に `guild.fetch_channel()` でログチャンネルを Discord から取り直す（Gateway の反映待ちの間に公開先へ送らない）。チケット作成・担当の通知も同じ
- 状態変更ルートは本文を受けて CSRF を確認した後に権限を照会する（受信中の剥奪を古い認可のまま使わない）
- 処罰・検知・クラスタ通知・不正 Bot/Webhook 検知・Anti-Nuke のログ送信にも同じ非公開判定を適用
- `/setup` は検証した基準の設定で変更を計算し、未検証のログチャンネルを書き戻さない（Web も変更のないログチャンネルは保存しない）
- 保存しないプレビュー（`POST /api/guilds/{id}/welcome/preview`）は表示用キャッシュの認可に戻し、AST テストで read-only を明示
- 閉じられなかったときの案内にログチャンネル側の理由を含める
- `backup_to()` は独立した接続で実行（共有の書き込みロックを長時間占有しない・未コミット行を含まない）
- 棚卸しに合わせて判断用 getter（`tickets.*`・`lockdown.get_active`・`reminders.list_active`・`sticky.pending_channels`）を `db.read()` へ移し、残りとトレードオフを `services/README.md` に明記

## 補足

- この PR は `fix/manus-security-high-medium` のみを対象にしています（Kilo Code 側の PR #26・Issue には触れていません）。
- 最終 head: `5d46690`（CI: Python 3.11/3.12）。テスト総数 **1126**。
