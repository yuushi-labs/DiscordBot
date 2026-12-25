# services/ — ビジネスロジック・DB 操作層

**Discord 側の Cog と、将来の Web ダッシュボード（`web/`）の両方から使う共通ロジックを置く場所です。**


> 第 1 弾・第 2 弾・第 3 弾（UX 改良と Web ダッシュボード）・第 4 弾（口コミ改善の追加対応）・第 5 弾（自己再起動 / 一般コマンドの ephemeral 設定）・第 6 弾（サーバーサイドセッション / ダッシュボード改善）・第 7 弾（Jev AI モデレーション）・第 8 弾（詳細監査ログ）・第 9 弾（レベル・XP）・第 10 弾（スティッキーメッセージ `sticky`）・第 11 弾の第 1 段階（サーバー構成バックアップ `backup`）・バックアップ第 2 段階（ドライラン差分表示）・バックアップ第 3 段階（安全モード復元）・第 11 弾の第 2 段階（不正 Bot 追加・外部 Bot/Webhook 監視 `bot_guard`）・第 13 弾（スターボード `starboard`）・分散スパム（クロスユーザー連投）とソルト対策・UX 第 4 弾（スティッキーの Embed 化・チケットパネルの本文編集）・第 15 弾（認証パネル `verify`）・第 16 弾（自動ボイスチャンネル `tempvoice`）・第 17 弾（タグ・抽選の Web 化と定期アナウンス `announce`）・第 18 弾（警告の累積オート処置 `warn_escalation`）・第 19 弾（`/setup` 司令塔 第 1 弾＝機能カタログ `setup_catalog`・一括プリフライト `setup_preflight`・ID 記録と理由残留 `setup_state`）・第 20 弾（サーバー防衛レーダー `defense_radar` 第 1 弾）・第 22 弾（スティッキーロール `sticky_roles`）・第 23 弾（サーバー統計カウンター `counters`）・第 24 弾（NGワードフィルタ `ngword`）・第 25 弾（チケットの自動クローズ）・第 26 弾（Anti-Nuke 追加トリガー）・第 27 弾（招待トラッカー `invites`）・第 28 弾（ボタン式ロールパネル・期限付きロール `temp_roles`）・第 29 弾（NGワードの Discord AutoMod 同期）・第 30 弾（キーワード自動応答 `autoresponder`）・第 31 弾（権限監査スコア `perm_audit`）・第 32 弾（チケットの事前フォーム・Web 返信）・第 33 弾（監査ログのカバレッジ拡張）・第 34 弾（Web 認証＋認証待ちの一括承認）・第 35 弾（イベント募集 `event`）に合わせて更新済み（**スキーマ v46**・86 テーブル。v20 は `rolepanel_panels.short_id`、v21 は `backup_restore_links`、v22 は `ticket_panels.title` / `description` の追加、v23 は `verify_settings` / `verify_challenges`、v24 は `tempvoice_settings` / `temp_voice_channels`、v25 は `announcements` の追加、v26 は `announcements.revision` / `last_sent_slot` の追加、v27 は `warn_rules` / `warn_rule_firings` の追加、v28 は `setup_assets` / `setup_blocked` の追加、v29 は `radar_settings` / `radar_bands` / `radar_incidents` / `radar_evidence` / `radar_join_events` / `radar_releases` / `radar_audit_logs` の追加、v30 は `suggestion_settings` / `suggestions` / `suggestion_votes` の追加、v31 は `rolepanel_panels.updated_at` の追加、v32 は `radar_network_settings` / `radar_network_signals` / `radar_network_appeals` / `radar_network_audit_logs` の追加、v33 は `guild_settings.panic_incident_actions_enabled` / `panic_incident_actions_hours` と `lockdowns.incident_actions` の追加、v34 は `sticky_role_settings` / `sticky_role_snapshots` の追加、v35 は `counter_config` / `stat_counters` の追加、v36 は `ngword_settings` / `ngword_entries` の追加、v37 は `ticket_autoclose_settings` の追加と `tickets.last_activity_at` / `autoclose_warned_at` / `autoclose_state` / `autoclose_claimed_at` / `autoclose_retry_at` の追加、v38 は `guild_settings.antinuke_extra_detection_enabled` / `antinuke_extra_punish_enabled` の追加、v39 は `invite_tracker_settings` / `invite_cache` / `invite_uses` の追加、v40 は `rolepanel_panels.style` / `revision` の追加と `temp_role_settings` / `temp_roles` の追加、v41 は `ngword_automod` の追加、v42 は `autoresponder_settings` / `autoresponder_rules` の追加、v43 は `ticket_panels.form_questions` / `revision` と `tickets.form_answers` の追加、`ticket_web_reply_settings` の追加、v44 は `audit_log_config.event_categories` の追加、v45 は `verify_web_requests` の追加、v46 は `event_settings` / `events` / `event_rsvps` の追加）。サービスを追加・変更・削除したら、**同一コミット / PR 内で**このファイルを更新してください（[`../AGENTS.md`](../AGENTS.md) 第 1 章・第 2 章）。


## この層に置くもの

- 判定・処置・設定・履歴の読み書きといったコアロジック（Heat の計算、プリセットの適用、処置段階の決定、警告 / 処罰履歴の記録、構成スナップショットの保存など）。
- SQLite の読み書き（スキーマ・クエリ・トランザクション・マイグレーション）。

## この層に置かないもの

- `discord.py` の UI：`View` / `Button` / `Select` / `Modal`、Embed の組み立て、`discord.Interaction` を前提にした処理。
- コマンド定義。これらは `cogs/` 側に置き、`services/` の関数を呼ぶだけにする。

理由: 将来 Web ダッシュボードを追加しても、Discord 用と Web 用でロジック・DB 操作を二重実装しないため（[`../SPEC.md`](../SPEC.md) 第 3 章）。`services/` は `discord` を import しない（`tests/test_structure.py` が検査する）。

## 実装ルール

- 1 ファイル = 1 機能領域。名前は扱う機能が分かるものにする。
- DB 接続は [`services/database.py`](database.py) の `Database` に集約し、接続時に `PRAGMA journal_mode=WAL;`・`PRAGMA busy_timeout=5000;`・`PRAGMA foreign_keys=ON;` を設定する（SPEC 第 2 章）。
- DB アクセスは `aiosqlite` で非同期に行い、Discord のイベントループをブロックしない。
- **書き込みは必ず `db.transaction()`（または `db.write()`）を通す。** 接続は全サービスで 1 本を共有するため、モジュールごとの `asyncio.Lock` では `BEGIN` / `commit()` / `rollback()` を排他できない（別サービスの `commit()` が進行中の書き込みを確定し、`BEGIN` が `OperationalError` になる）。
- **判断に使う読み取りは `db.read()` を通す。** 接続は 1 本のため、`db.conn` を直接使う `SELECT` は別コルーチンがまだ commit していない（あとで rollback され得る）書き込みを見てしまう。処罰・認可・送信先・自動保存などの判断に使う値は `async with db.read() as conn:` で書き込みと排他して読む。表示専用の集計・一覧は `db.conn` を直接使ってよいが、判断に使うことが分かった時点で `read()` へ移す（2026-12-12 の Manus レビュー `[中]` 対応）。
  - `db.read()` に移した判断用 getter: `guild_settings.get_settings` / `has_settings`、`logging.get_config` / `has_config`、`welcome.get_settings`、`sticky_roles.get_settings`、`levels.get_config` / `has_config` / `pending_reward_guilds`、`sticky.get_config` / `has_config` / `pending_channels`、`backup.get_config` / `due_guilds`、`role_conflicts.current_role_groups`、`detections.get`、`slowmode.get` / `due`、`setup_sessions.get`、`tickets.get_panel` / `get_open_by_user` / `get_latest_by_user` / `get_by_channel`、`sessions.get`、`giveaway.get`、`polls.get`、`announce.get`、`view_state.get`、`rolepanel.get_panel` / `get_panel_by_short_id`、`lockdown.get_active`、`reminders.list_active`。
  - 棚卸しの結果 `db.conn` を直接読んでいるままの関数は次のとおり。いずれも**表示・一覧・候補列挙**で、状態を変える判断は `transaction()` 内の条件付き UPDATE で行う（読んだ値が古くても二重実行にならない）。**メッセージごとのホットパス**（`heat.get_heat`・`levels.get_user`・`afk.get_afk`・`bot_guard.has_message_event` など）は、書き込みトランザクションの後ろに並ぶと返信が遅れるため、意図的に直接読むままにしている（値はスコア計算・表示に使い、書き込みは条件付き UPDATE）。
  - `db.read()` は書き込みロックを取るため、**書き込みトランザクション中は待つ**（未コミット値を読まない代償）。トランザクションは短く保ち、長くかかる `backup_to()`（`VACUUM INTO`）は独立した接続で実行して共有ロックを占有しない。
  - `db.read()` はトランザクションを開いた本人のタスクならその接続を返し（ロックを取り直さない）、トランザクション中の**子タスク**からは `RuntimeError` にする（親の commit を待って止まらないため）。
- **トランザクション内で他のサービス関数や `db.write()` を呼ばない。** `transaction()` は接続単位のロックを取るため、ブロック内で書き込み系サービス（例: `backup.create_snapshot()`）を呼ぶと同じロックを再取得しようとして停止する。ブロック内は取得した `conn` で SQL を実行し、他のサービスはブロックの外で呼ぶ。
- 日時は `datetime.now(UTC)` の ISO 8601 文字列で保存する（`datetime.utcnow()` は使わない）。
- **文字列の ID は `isdecimal()`（十進数字）で検証し、`int()` の変換は try で守る。** `isdigit()` は `²`・`①` のような「数字に見えるが `int()` で読めない文字」も通し、`invalid literal for int() ...`（英語の内部メッセージ）が利用者向けの案内に出てしまう。4300 桁を超える数字も `int()` の変換上限で `ValueError` になるため、日本語の `ValueError` にそろえる（2026-12-13 の第 3 弾監査）。
- 公開関数には型ヒントを付け、戻り値は Discord 側で扱いやすい `dataclass` / `dict` にする。discord.py のオブジェクトを引数・戻り値にしない。

---

## サービス一覧

| ファイルパス | 機能概要 | 主に扱うテーブル | 利用元（Cog / Web） | 備考 |
| --- | --- | --- | --- | --- |
| `services/database.py` | SQLite 接続・PRAGMA・マイグレーション・トランザクション・`VACUUM INTO` バックアップ | 全テーブル / `schema_version` | 全 Cog / Web | 接続の唯一の入口（スキーマ v46）。`backup_to()` は独立した接続で実行し、共有の書き込みロックを長時間占有しない
| `services/revision.py` | 同時編集の世代（`revision`）の正規化・欠落（`absent`）の表現・競合例外 `RevisionConflict` | なし | `services/guild_settings.py` / `services/welcome.py` / `services/rolepanel.py` / Web | Discord 非依存。revision の比較は各サービスの書き込みトランザクション内で行う |
| `services/update.py` | 自己更新（`git pull --ff-only` の実行と結果分類、`requirements*.txt` / `constraints.txt` 変更時の `pip install`、`.env.example` に増えた項目の `.env` への自動追記） | なし | `cogs/owner.py`（`/update`）・`main.py`（起動時の `sync_env_at_startup()`） | Discord 非依存。失敗理由を日本語に分類し、成功時だけ再起動する。`.env` は既存の値を変えず、差分が無ければ書き換えない |
| `services/bot_bridge.py` | Bot → Web のスナップショット（ギルド名・チャンネル（`type` / `private` / `nsfw` / `restricted`）・ロール・レイテンシ・稼働時間・ゲートウェイ接続）と、Web → Bot の**操作ランナー**（`backup.create`・`config.changed`）。**鮮度付きの稼働状態 `snapshot_status()`**（更新が 90 秒超で `stale: True`・実効 `ready: False`、ゲートウェイ切断も `ready: False`）。`discord` 非依存 | なし（メモリ） | `main.py` / `web/` | 同一プロセスで動く Web が Bot のライブ状態を参照し、ライブ状態が要る操作（手動バックアップの作成）と設定キャッシュの破棄を Bot 側で実行するためのブリッジ。Bot 未起動のときは `BotUnavailable` |
| `services/command_stats.py` | コマンド実行の日別集計（成功 / 失敗） | `command_stats` | `main.py` / `web/` | 統計画面の「よく使うコマンド」の元データ |
| `services/analytics.py` | 検知・処罰・チケット・利用状況の集計（日別・内訳・担当者別） | `detections` / `punishments` / `tickets` ほか（読取） | `web/` | Web 統計画面と API の集計 |
| `services/dashboard.py` | Web からの設定変更監査ログの記録・一覧（キーワード・期間・ページング）と、各サービスが受け取る監査ペイロード（`dict[str, object]`）を `record_with_conn` の型へ変換する `audit_detail` / `audit_actor_id` / `audit_guild_id`（`detail` は JSON にできる形へ、`actor_id` / `guild_id` は数値でない値を捨てる）。`action_label` は `settings.update` などの内部キーを画面用の日本語ラベルにする | `dashboard_audit_logs` | `web/`・`services/rolepanel.py` / `services/tickets.py` / `services/tempvoice.py` / `services/verify.py` / `services/welcome.py` | 誰がいつ何を変えたかを残す。監査ログの記録で設定の保存を失敗させない（変換は記録側で行う） |
| `services/sessions.py` | Web ダッシュボードのサーバーサイドセッション（保存・取得・削除・期限切れ掃除・署名鍵の解決） | `web_sessions` / `app_meta` | `web/` | Cookie には短い `session_id` だけ。`SESSION_SECRET` 未設定時は DB と同じディレクトリの `.session_secret`（既定 `data/.session_secret`・`0600`。旧 `app_meta` の鍵は移行して削除）に一度だけ生成した鍵を保存し、再起動後も維持する。ファイルを書き込めない環境では `app_meta` に保存するフォールバックがある（その場合だけ鍵が DB に含まれる）。アクセストークンは **`enc:v2:`**（AES-256-GCM。鍵は HKDF-SHA256 でセッション秘密 + salt から導出、AAD に接頭辞と salt）で保存し、nonce は毎回 `os.urandom(12)`。旧 `enc:v1:`（HMAC-XOR）と平文は**復号しない・書き換えない**（案A クリーン切替。該当セッションは再ログイン）。空でないトークンに鍵が無いときは平文を返さず `ValueError`。**旧版（`enc:v1:`）へ切り戻す前に `web_sessions` を空にする**（旧版は `enc:v2:` の値を平文と誤認して `enc:v1:` で包み直すため。全セッション失効→再ログインで復旧する） |
| `services/tuning.py` | 既定値（Heat 配点・しきい値・プリセット倍率・レイド/Anti-Nuke 閾値など）を 1 か所に集約 | なし | 全サービス | SPEC 9.4・第 11 章 #1/#3/#13 で確定（2026-12-18）。変更はここ・テスト・SPEC 9.4 を同時に更新する。ギルド単位の上書きは `overrides` で行う |
| `services/settings_validation.py` | ギルド設定の入力検証・正規化を 1 か所に集約（ID・数値・上書き・プリセット切替時のしきい値正規化・AI 設定の範囲検証・設定ペイロードの純粋検証・`/setup` 数値 Modal の入力）。既存の入口ごとのエラーメッセージを維持 | なし | `web/`・`services/guild_settings.py`・`services/logging.py`・`services/levels.py`・`cogs/setup/` | Discord 非依存。Web と Cog で同じ基準を使う。`guild_settings` は `check_ai_*` / `validate_overrides` / `_coerce_id` などの既存名を互換のため再輸出する |
| `services/guild_settings.py` | ギルド設定（プリセット・ドライラン・ログ CH・管理者/Mod ロール・除外ロール・隔離ロール・数値上書き・一般コマンドの ephemeral 表示・不正 Bot/Webhook 監視・パニック時の Incident Actions の opt-in 設定・Anti-Nuke 追加トリガーの検知/自動処罰スイッチ） | `guild_settings` | `cogs/setup/` / `cogs/admin/` / `cogs/antiraid/` / `cogs/ui.py` / Web | `get_settings` は未保存なら既定値を返す（書き込まない）。`update_settings` は**トランザクション内で読んだ確定値を返す**（commit 後の読み直しが失敗しても、保存済みの値を「保存していません」と報告しない）。`ephemeral_public_commands`（既定 `False`）。隔離ロールを残したままドライランを OFF にする保存は、`dry_run_disable_authorized`（実行者の管理者確認）が無いと拒否し、書き込みトランザクション内の最新状態で隔離ロールを再検証する（`dry_run_disable_validated_roles` で「検証した隔離 ID と管理者/除外ロールの構成」を渡したときは、保存対象と一致したときだけ再検証を省く）。ログチャンネルは、検証した基準（`log_channel_checked_against`）と書き込みトランザクション内の最新値が違えば保存しない（後から直された値を古い値で戻さない） |
| `services/setup_catalog.py` | `/setup` 司令塔の**共通機能カタログ**（Discord 非依存）。16 機能の「必須 / 任意」「現在の状態（完了 / 未設定 / 意図的OFF / 権限不足 / 要手動対応）」「必要権限」「始め方」を構造化して返す。**完了の定義**: 未設定（まだ触っていない）と意図的OFF（設定したうえで OFF）を混ぜない | なし | `cogs/setup/`（機能チェックリスト・ダッシュボードの集計）/ Web（将来） | 状態は各サービスの設定とギルドのライブ状態を `dict` にそろえて評価する。ON の機能は**いま動くか**まで見る（AI は実行環境の鍵の有無、認証パネル・チケットは投稿先と投稿メッセージの実在、ウェルカムは通知先で Bot が投稿できるか、アナウンスは投稿先が使えるか、スターボードの転載元は実行側と同じ `starboard_service.channel_problem()` で判定（送信権限は不要）、スティッキーは有効件数）。確認できなかったものは削除と区別して理由に添える。読めなかったもの（`settings_unknown` / `assets_unknown` / `blocked_unknown`）は「未設定」「記録なし」と混ぜず、`Checklist.read_problems` として返す。`build_checklist()` は `setup_preflight.run()` の診断結果を機能へ結び付け、`setup_blocked` の理由（部分適用の残り）を「要手動対応」として上書きする。読み取りのみ |
| `services/setup_preflight.py` | `/setup` の**一括プリフライト**（Discord 非依存）。Bot のギルド権限・ロール階層（Bot より上/外部連携/削除済み）・ログチャンネルの非公開性（公開・確認不能・投稿不可）・`/setup` が作成したロール/チャンネルの有無をまとめて診断 | なし | `cogs/setup/` / `services/setup_catalog.py` / Web（将来） | 読み取りのみで、Discord にも DB にも書き込まない。権限は `administrator` を全権限として扱う。**確認できなかった値は fail-closed**（`bot_can_send` が `True` でなければ問題、位置の不明なロール・既定ロール（`@everyone`）は付与できない、作成物の記録を読めなければ「残っています」と言わない）。渡された権限の並びは先頭で実体化し、イテレータを渡されても本文と戻り値が同じ結果になる。足りない権限・問題のあるチャンネル/ロールを返し、カタログが「権限不足（Bot に無い）」と「要手動対応（Bot からは直せない）」を分けて表示する。ID の文字列は十進数字だけを受け付ける  カタログが「その設定のときだけ要る権限」を判定できるよう、`bot_missing_permissions()` も公開する（`administrator` は全権限として扱う）。 |
| `services/perm_audit.py` | サーバー権限監査スコア（Step 3-⑮）の純粋診断。スナップショット（roles / channels / bot_top_role_position / bot_permissions / `verification_level` / `explicit_content_filter` / `mfa_level`）と `guild_settings` から、0〜100 点の安全度スコア・ランク（A〜D）・重大度付きの改善提案 `Finding`（`@everyone` の危険権限、`administrator` のロール数・人間の実人数・外部連携、Bot の防御権限と階層、`@everyone` のチャンネル上書き、管理ログ/詳細監査ログの公開、検証レベル・露骨なコンテンツフィルタ・2FA 要件（discord.py の `MFALevel` の名前 `disabled`／旧名 `none`））と、減点しない設定のヒント `Hint`（ドライラン・ログチャンネル・隔離ロール・管理者/Mod ロールの未設定、確認できなかった項目）を返す | なし（読み取り専用。DB にも Discord にも書き込まない） | `cogs/perm_audit.py`（`/audit`） / `web/routes/audit.py`（`/guilds/{id}/audit`） | Discord 非依存。危険権限の名前・ビットは `role_validation.PERMISSION_BITS` と `tuning.DANGEROUS_ROLE_PERMISSIONS` を唯一の出どころにする。確認できない値（`is_default` の無い既定ロール、`private` が `None` のチャンネル、権限値が欠けたロール、スナップショットに無い基本設定）は推測で加点も減点もせず `Hint` に残す。Moriq の防御設定の設定漏れは減点しない。管理者権限の実人数は整数（取れなければ `None`）で受け取り（取れなければ判定せずヒント）、数えるのは Cog / `main.web_action` の `perm_audit.member_counts` |
| `services/setup_apply.py` | `/setup` の**部分適用の規則**（Discord 非依存）。変わった項目の判定（画面を開いた時点の値を基準にできる）・保存するまとまりの順（ロール群 → ログ → 基本設定 → AI）・保存結果の照合（同時更新で見送られた場合との区別）・残すべき保留理由（すでに値が入った項目の古い理由は残さない） | なし | `cogs/setup/` / Web（将来） | Cog から保存規則を切り離し、Web など別の入口でも同じ規則を使えるようにする。ライブの権限・ロール検証と画面の描画は Cog に残す  ドライランを OFF → ON にする保存では `save_groups(dry_run_first=True)` で `dry_run` を先頭のまとまりにする（ロール群を先に確定させて「実処置が動く状態」を残さない）。 |
| `services/setup_state.py` | `/setup` の**作成物の ID 記録**（`setup_assets`）と、**部分適用で保存できなかった項目と理由**（`setup_blocked`） | `setup_assets` / `setup_blocked` | `cogs/setup/` / `services/setup_catalog.py`（理由の表示） | 作ったロール・チャンネルは名前ではなく ID で残し、**書き込み後に実際に保存された行を返す**（再記録では作成時刻・作成者が変わるため）。同名の既存ロールを再利用した場合は作っていないので記録しない。ID の文字列は十進数字だけを受け付ける（`int("1_2")` を `12` と読み違えない）。理由は `merge_blocked()` が**今回扱った項目だけ**を置き換え（触っていない項目の理由を残し、保存できた項目の理由は消す）、`set_blocked()` だけがすべて置き換える |
| `services/ai_moderation.py` | Jev AI（TypeSafe System One）による悪質度の補助判定。本文の正規化・マスク・圧縮、応答の厳格検証、サイクル（毎月 17 日 00:00 UTC）ごとの予算を仮予約→実精算、ギルド別レート制限・同時実行上限・サーキットブレーカー・短期キャッシュ、既定 OFF のデバッグ出力（点数／本文の 2 段階） | `ai_usage_cycles` / `ai_reservations` / `ai_detections` | `cogs/antiraid/`（`on_message`）/ `cogs/admin/`（`/ai`）/ `web/` | API キー未設定・ギルド未 opt-in なら何もしない。仮予約は条件付き UPDATE で二重精算を防ぎ、起動時に未精算を回収。処罰の実行可否は Cog 側の独立ルール（AI 単独の Kick/BAN なし）。デバッグ出力はローカルの標準出力だけに出し、Discord・Web には流さない |
| `services/logging.py` | 詳細監査ログの設定（ギルド単位の opt-in 既定 OFF・送信先・除外チャンネル・本文記録・保持日数）と、イベントの保存・保持期限のクリーンアップ。監査ログの実行者特定は厳密一致のみ | `audit_log_config` / `audit_log_events` | `cogs/logging.py` / `cogs/levels.py`（報酬スキップの記録） / `web/`（機能設定の監査ログ画面） | 保存可否・本文の扱い・保持日数は書き込みトランザクション内の最新設定で判断。本文は `record_content` が ON のときだけ保存。記録時に同じトランザクションで期限切れを削除 |
| `services/levels.py` | レベル・XP の設定（opt-in 既定 OFF・クールダウン・除外 CH・通知・XP 範囲）、XP とレベルの計算、加算バッファと一括フラッシュ、ランキング、報酬ロール（XP リセット時は付与待ち報酬も捨てる） | `level_config` / `level_users` / `level_rewards` | `cogs/levels.py` / `web/`（機能設定のレベル画面・報酬ロール） | Discord 非依存。メッセージごとにコミットせず `XPBuffer` に溜め、フラッシュ時はトランザクション内の最新設定で OFF のギルドを除外。失敗時はバッファへ戻す |
| `services/bot_guard.py` | 不正な Bot 追加の許可判定（オーナー・管理者・管理者/Mod ロール・除外ロール）と、外部 Bot・Webhook 投稿の強いシグナル（招待・`@everyone`・大量メンション）抽出、Webhook 自動削除の条件、剥離してよい危険権限ロールの判定（純粋関数）、Bot 追加・Webhook 違反の履歴 | `bot_guard_events` | `cogs/antiraid/` / Web（予定） | Discord 非依存。実行者が特定できない場合は許可しない（fail-closed）。**Bot 本体は実行者を特定できなくても止め、実行者への処罰だけを特定できたときに限定する**。履歴で再追加・繰り返し違反を数える |
| `services/sticky.py` | スティッキーメッセージ（チャンネル下部に残る固定メッセージ）の設定（opt-in 既定 OFF・デバウンス・再投稿間隔の下限）、チャンネルごとの登録・削除・一時停止、再投稿の判定（最新メッセージが自分か・間隔の残り）、投稿 ID の compare-and-set | `sticky_config` / `sticky_messages` | `cogs/sticky/` / `web/`（機能設定の固定メッセージ画面） | Discord 非依存。送信・削除は Cog 側。`record_post()` は読んだ時点の `last_message_id` が一致したときだけ記録する（`expected_created_at` を渡したときは登録の世代 `created_at` も照合。Cog は毎回渡す）。世代が違う場合は作り直された登録なので記録せず、呼び出し側が自分が貼った 1 件を取り消す。`remove_sticky()` も `expected_created_at` を渡したときだけ世代を照合する（Cog は確認画面の世代を渡す）。`set_paused()` は自動停止の理由（`paused_reason`）を残し、再開で消す |
| `services/sticky_roles.py` | スティッキーロール（退出→再参加時のロール自動復元）の設定（opt-in 既定 OFF・対象モード `selected` / `all_safe`・対象/除外ロール・保持日数 1〜90 日）と、退出時のスナップショットの保存・取得・消費（`take_snapshot`）・期限切れ掃除・件数上限、復元してよいロールを選ぶ純粋関数 `select_role_ids` | `sticky_role_settings` / `sticky_role_snapshots` | `cogs/sticky_roles.py` / `web/`（機能設定のスティッキーロール画面） | Discord 非依存。ロールの安全性（危険権限・チャンネル上書き・Bot 階層・予約ロール）の判定は Cog と `role_validation` が行う。`update_settings` は `revision`・`expect_role_ids`・`expect_enabled` をトランザクション内で照合する |
| `services/ngword.py` | NGワードフィルタ（Step 1-⑤）の設定（opt-in 既定 OFF・処置 `delete`/`heat`/`warn`・除外ロール/チャンネル）と、単語・フレーズ（最大 200 語）・正規表現（最大 20 本）の検証・登録・削除、日本語の崩し書き正規化（NFKC・不可視文字除去・カナ統一・長音除去・記号/空白挟みの連結）と英単語の境界判定、ReDoS を防ぐ正規表現チェック、本文からの一致判定 — 純粋関数と DB 操作 | `ngword_settings` / `ngword_entries` | `cogs/antiraid/`（`/filter` とメッセージ受信時の判定） / `web/`（機能設定の NGワード画面） | Discord 非依存。生メッセージ本文は保存しない（検知は既存の `detections` のルール `ngword` と詳細監査ログのメタ情報のみ）。コードブロック（閉じられていないものは末尾まで）・カスタム絵文字・メンションは判定の対象外（インラインコードは逆引用符でのすり抜けを防ぐため判定）。ASCII 英数字の語は長い英単語の一部に一致させない（`ass` が `class` に一致しない）。Heat 加算時は `tuning.HEAT_WEIGHTS` の `ngword`（既定 3.0）を使う |
| `services/ngword_automod.py` | NGワードの Discord 純正 AutoMod 同期（Step 2-⑥）。NGワードの単語・フレーズを KEYWORD ルールのキーワードへ変換（ASCII 英数字だけの語は単語単独、それ以外は `*語*` の部分一致。日本語は正規化後の `match_key`）し、上限（ルール 6 個・1 ルールあたり 1000 語・1 語 60 文字）でクランプ、正規表現・使えない文字・上限超過はスキップ理由ごとに件数と例を集計。除外ロール 20 件・除外チャンネル 50 件を超えた場合は Cog 側が同期を失敗にする（`build_exempt_plan` の `dropped_*`）。Bot が作成した専用ルール（管理タグ `AUTOMOD_RULE_NAME`・保存 ID・作成者 = Bot）だけを編集・削除の対象にし、手動ルールには触れない判断（`resolve_managed_rule`）と、自動同期の設定・同期状態（最終同期時刻・ルール ID・同期/スキップ件数・最終エラー）の DB 操作 | `ngword_automod` | `cogs/antiraid/automod.py`（Discord API 呼び出し・権限確認） / `web/`（機能設定の NGワード画面の AutoMod カード） | Discord 非依存。既定は自動同期 OFF。`record_sync_success` / `record_sync_failure` は設定の世代 `updated_at` を変えない（同期で Web の同時編集検知を進めない）。`ngword_entries` / `ngword_settings` は変更しない |
| `services/starboard.py` | スターボード（リアクションを集めたメッセージの転載）の設定（opt-in 既定 OFF・転載先・絵文字・しきい値）、転載対象の明示許可、スターの記録（1 人 1 票・自己スターと Bot の除外）、転載の確保 → 記録（二重投稿の防止） | `starboard_config` / `starboard_channels` / `starboard_stars` / `starboard_entries` | `cogs/starboard.py` / `web/`（機能設定のスターボード画面） | Discord 非依存。公開・非 NSFW の判定は Cog が `channel_problem()` に真偽値を渡して行う。`claim_post()` は未登録なら「送信中」の行を作り、`CLAIM_STALE_SECONDS` を過ぎた送信中は取り直す。`complete_post()` は `board_message_id IS NULL` のときだけ記録する（二重転載を防ぐ） |
| `services/counters.py` | サーバー統計カウンター（チャンネル名にメンバー数・オンライン数・Bot 数などを自動表示）の設定（opt-in 既定 OFF・更新間隔 10〜1440 分・`revision`）、カウンターの CRUD（最大 5 個・同じチャンネルは 1 個）、テンプレートの検証と桁区切りの整形、更新結果の記録（失敗回数・自動停止）、編集クールダウンの計算 | `counter_config` / `stat_counters` | `cogs/counters.py` / `web/`（機能設定の統計カウンター画面） | Discord 非依存。`render_name()` は `{count}` を桁区切りにし、100 文字を超えるときは数値を切らずに周囲の文字を詰める。`edit_cooldown_remaining()` で同じチャンネルへの編集を最短 10 分（`MIN_INTERVAL_SECONDS=600`）に制限し、`mark_failure()` は連続 3 回で自動停止する。`set_counter_enabled(..., False)` は失敗回数・自動停止・理由を消さず（ON に戻すときだけリセット）、`revision` で同時編集を検出する |
| `services/invites.py` | 招待トラッカー（Step 2-⑨）の設定（opt-in 既定 OFF・ログ通知チャンネル・Fake 判定日数 1〜30 日・新規アカウント 0〜90 日・`revision`）、招待コードと `uses` のキャッシュ、参加 1 件の帰属判定（推測しない。unknown / vanity と理由）、退出時の `left` / `fake` 判定、招待者ランキング・集計・履歴リセット | `invite_tracker_settings` / `invite_cache` / `invite_uses` | `cogs/invites.py` / `web/`（機能設定の招待トラッカー画面） | Discord 非依存。`detect_used_invite()` はキャッシュと最新一覧の `uses` 差分が 1 件だけのときに帰属し、キャッシュ欠落・複数候補・差分なし・一時招待の消失・招待者不明は `unknown` として理由を残す。バニティ URL の使用数が増えたときだけ `vanity`（招待者なし）。`record_join()` / `record_leave()` は無効なギルドでは何も書かない |
| `services/heat.py` | Heat の加算・減衰・段階決定・プリセットしきい値。数値上書きの上限（`MAX_DECAY_PER_MINUTE` / `MAX_WEIGHT` / `MAX_THRESHOLD`）を保存層・`/setup` Modal・Web で共有 | `heat_state` | `cogs/antiraid/` / `cogs/setup/` / Web | `Stage`（`none`〜`ban`） |
| `services/antispam.py` | メッセージ 1 件のスパムシグナル（招待・リンク・メンション・絵文字・連投・類似文）と、末尾ソルト（ランダム文字列）を除いた核の類似判定、チャンネル単位の複数人分散スパム（クロスユーザー連投）— 純粋関数 | なし | `cogs/antiraid/` / Web | Discord 非依存。短文は厳しい閾値（0.9）のまま、核が長いときだけ緩い閾値（0.8）を使う |
| `services/raid.py` | 参加急増（レイド）判定・JoinGate 条件判定 — 純粋関数 | なし | `cogs/antiraid/` / Web | Discord 非依存 |
| `services/antinuke.py` | 監査ログの危険操作判定（大量削除・大量 BAN/Kick・管理者付与）— 純粋関数 | なし | `cogs/antiraid/` / Web | Discord 非依存 |
| `services/moderation.py` | 警告・処罰履歴の記録 / 照会（キーワード・期間・ページング）、タイムアウト上限クランプ | `punishments` | `cogs/admin/` / `cogs/antiraid/` / Web | 履歴は新しい順 |
| `services/warn_escalation.py` | 警告の累積オート処置（ルールのしきい値・対象期間・処置・ON/OFF の CRUD、警告回数の集計、発動する**1 ルール**の選択、同じルールを同じ人に一度だけ発動する確保 `claim()` と結果の記録 `finish()`） | `warn_rules` / `warn_rule_firings` | `cogs/admin/`（`/warn` のあと・`/warnrule`）/ Web（機能設定の警告ルール画面） | Discord 非依存。作成しただけでは OFF（明示 opt-in）。しきい値はギルド内で一意。条件を満たす未発動のルールのうち**いちばん高いしきい値**（同点は重い処置）を 1 つだけ選び、`UNIQUE (guild_id, rule_id, user_id)`（`status != 'failed'` の部分索引）で**二重処置しない**（同時の警告でも確保できた 1 件だけが実行）。処置の可否（サーバー所有者・Bot・管理者/除外ロール・階層・Bot の権限・ドライラン）は Cog 側が確かめ、見送り・失敗の理由も `finish()` で残す（fail-closed）。ルールの変更は `revision` で世代を持つ |
| `services/defense_radar.py` | サーバー防衛レーダー（第 1 弾）。ギルドごとの設定（opt-in 既定 OFF・シャドウ運用 既定 ON・プリセット・除外ロール・ログ/通知先・猶予時間・シグナル別の重み・カテゴリ上限）とバンド（低 / 中 / 高 のしきい値・動作・継続時間・自動解除・Mod 承認・通知先）、参加記録からの採点（0〜100・カテゴリ上限・24 時間の時間減衰・根拠の内訳）、インシデントの集約と要確認キュー、判断の確保（`claim`）とフィードバック、時間付き隔離の解除予定、シミュレーションプレビュー、監査ログ | `radar_settings` / `radar_bands` / `radar_incidents` / `radar_evidence` / `radar_join_events` / `radar_audit_logs` | `cogs/radar.py` / Web（機能設定の防衛レーダー画面） | Discord 非依存。`enabled` と `shadow_mode` の既定（OFF / ON）を守り、シャドウ運用・バンド OFF・猶予時間内・`antiraid` ロックダウン中・`verify` 待ち・隔離/タイムアウト中は**処置しない**（`action_plan()`。キック / BAN は動作に無い）。同一ユーザー・同一時間窓は `UNIQUE (guild_id, user_id, window_key)` で 1 件に集約し、証拠は `radar_evidence` に追記するだけ（冪等）。しきい値は保存時に `低 < 中 < 高` を検証し、真偽値は `coerce_bool` で厳密に読む（`"false"` を True にしない）。設定の変更は `revision` で世代を持ち、`expected_revision` で同時編集を検出する。`claim()` は同時押しに 1 人だけ勝たせ、`radar_releases` の期限到来分を Cog が解除する。`action_config_problem()` は有効なバンドの処置を Bot が実行できる構成か（権限・隔離ロールの階層）を確かめ、Cog / Web は保存の前に `validate_actions=True` で検証する（Web は Bot のスナップショットで検証し、スナップショットが無いときの有効化は拒否。fail-closed） |
| `services/defense_radar_network.py` | サーバー防衛レーダー（第 2 弾 Phase A）。サーバー間 opt-in 共有ネットワークの土台（受信/送信の個別同意・一方向 `source_hash` 匿名化・TTL 7/14/30 日と 24h→7d 時間減衰・単独上限 10 点 / 全体上限 25 点・撤回・異議申立ての即時凍結と裁定・監査ログ） | `radar_network_settings` / `radar_network_signals` / `radar_network_appeals` / `radar_network_audit_logs` | Phase A 単体検証（将来 `cogs/radar.py`・Web 連携） | Discord 非依存。受信・送信とも既定 OFF。生ギルド ID をシグナル表に保存しない。同一時間窓は冪等集約。`disputed` は即時 0 点扱い |
| `services/suggestions.py` | 匿名意見箱・目安箱（設定 CRUD・投稿・クールダウン判定・投票トグル・承認ステータス更新・スコア順一覧） | `suggestion_settings` / `suggestions` / `suggestion_votes` | `cogs/suggestions.py`（`/suggest`） | Discord 非依存。匿名設定（既定オン）時は公開 Embed・一覧に `author_id` を含めない |
| `services/punishment_notice.py` | 処罰内容を対象メンバーへ伝える DM の文面（サーバー名・処置・検知項目・スタッフ連絡先）を組み立てる — 純粋関数 | なし | `cogs/antiraid/` | Discord 非依存・マークダウン無効化と長さ制限込み |
| `services/detections.py` | 荒らし検知ログの記録と誤検知解除（`released_at` は一度きり）、キーワード・期間・ページング付きの一覧と総件数、解除済みの古いアラートで処置を誤解除しないための `has_newer()`（同じ人により新しい、実際にタイムアウト・隔離をかけた検知があるか。お試し監視・解除済み・警告だけの検知は数えない） | `detections` | `cogs/antiraid/` / Web | 解除 Button の状態 |
| `services/setup_sessions.py` | `/setup` ウィザードの進行状態（`message.id` キー、JSON ドラフト） | `setup_sessions` | `cogs/setup/` | `cog_unload()` 時に最終更新から 24 時間を超えた行を掃除 |
| `services/lockdown.py` | 緊急ロックダウンの復旧情報（ギルド単位で 1 件、変更前の `@everyone` 送信権限） | `lockdowns` | `cogs/antiraid/` / Web | パネル送信の成否に依存せず先に永続化 |
| `services/slowmode.py` | 分散スパム検知時の一時スローモード（元の秒数の保存・クールダウン・復元予定時刻の判定） | `channel_guards` | `cogs/antiraid/` | Discord 非依存。`channel.edit` は Cog 側。再起動後も `due()` で復元できる |
| `services/view_state.py` | 永続 View の状態（`message.id` キー、種別＋JSON）と、実行中の保護（取得トークン付き `mark_active` / `unmark_active`） | `view_states` | `cogs/admin/` / `cogs/antiraid/` / `cogs/sticky/` | 確認 Button・検知ログ・パニックパネル |
| `services/backup.py` | サーバー構成スナップショットの保存・取得・削除、最大 3 枠のローテーション（手動は自動で押し出さない）、定期自動保存の設定と期限判定、payload のハッシュ・サイズ上限、**復元プレビュー（ドライラン差分）と復元プランの純粋計算**、復元で作った項目の対応（リンク） | `backups` / `backup_config` / `backup_restore_links` | `cogs/backup/` / `cogs/setup/` / Web | ペイロードは Cog 側で組み立てる（`cogs/ui.snapshot_payload`）。旧形式の行も読み、ハッシュ・件数・サイズは payload から導出して補う。`create_auto_snapshot()` は 1 トランザクションで設定・重複判定・古い自動の削除・保存まで行う。`build_preview()` は DB も `discord` も使わない同期関数で、`BackupPreview.plan` に実行計画（作成・更新・上書き・位置）を返す。`backup_restore_links` で再実行時の二重作成を防ぐ |
| `services/role_validation.py` | Bot スナップショット（辞書）からロール・チャンネル設定を検証（実在・`@everyone`・`managed`・危険権限・**チャンネル権限の上書き**・Bot 階層・テキスト/アナウンス）。ロール系設定の認可判定、**Web 用の配布ロール検証 `grant_role_problem` / `grant_role_problems`**（Bot の `role_assign_problem` と同じ基準）、**非公開ログチャンネルの検証 `private_log_channel_problem`**（`@everyone` 閲覧可・確認不能は拒否）、チャンネルを作る機能（チケットパネル・自動ボイスチャンネル）の認可 `can_manage_channels` / `can_manage_tickets`、サーバー全体の設定（抽選・定期アナウンス）の認可 `can_manage_guild`、タグの上書き・削除の認可 `can_manage_messages`、ドライラン解除時の隔離ロール再検証（`validate_dry_run_release`）、役割の違うロールの重なり判定（`overlap_problem`。部分適用では `overlap_problems` で**項目ごと**の理由を返し、隔離ロール側へ寄せる）、レベル報酬ロールの付与直前検証（`reward_role_problem`）、ID の並びを順序に依存せず比べる `ids_equal`（複数選択の送信順が保存順と違っても「変更なし」と扱う）— 純粋関数 | なし | `web/` / `cogs/setup/` / `cogs/levels.py` / `services/guild_settings.py`（`services/tuning.py` の危険権限リストを共有） | Discord 非依存。チャンネル上書きは非公開チャンネルの `view_channel` と上書き内の危険権限を検出。判定に必要な項目が欠けたスナップショットは fail-closed（設定・付与を拒否） |
| `services/temp_roles.py` | 期限付きロール（Temp Role）のギルド設定（opt-in 既定 OFF・最大期間 1〜365 日・`revision`）、付与記録の登録・延長・期限切れの取り出し・剥離の完了/失敗の再試行（上限で `failed`）・古い記録の掃除・期間の検証 | `temp_role_settings` / `temp_roles` | `cogs/temp_roles.py` / Web（`web/routes/roles.py`） | Discord 非依存。危険な権限・Bot 階層・予約ロールの判定は Cog が `cogs.ui.role_assign_problem` / `reserved_role_problem` で付与直前に行う |
| `services/role_conflicts.py` | 予約ロール（管理者/Mod・除外・隔離・認証で外す未認証ロール）と配布ロール（自動付与・ロールパネル・認証パネル）の重なりを調べる | `guild_settings` / `welcome_settings` / `rolepanel_panels` / `verify_settings`（読取） | `services/guild_settings.py` / `services/welcome.py` / `services/rolepanel.py` | 誰でも取れるロールが Bot 内特権と重なるのを保存時に拒否する（自動付与とパネルの共有・管理者/Mod と除外の重なりは許可） |
| `services/timeutil.py` | ISO 8601 日時の解釈・UTC 正規化・期限比較・秒数のクランプ — 純粋関数 | なし | `services/polls.py` / `services/giveaway.py` / `services/reminders.py` | Discord 非依存。`+09:00` などの表記揺れでも期限判定を誤らない |
| `services/search.py` | LIKE 検索のワイルドカード（`%` `_`）を無効化するパターン生成 — 純粋関数 | なし | `services/detections.py` / `services/moderation.py` / `services/dashboard.py` | SQL 側は `LIKE ? ESCAPE '\\'` |
| `services/duration.py` | 期間文字列（`10m` / `2h` / `1d` / `1h30m`）の解析と日本語表示 — 純粋関数 | なし | `cogs/reminders.py` / `cogs/giveaway.py` / Web | Discord 非依存 |
| `services/rolepanel.py` | ロールパネルの設定（タイトル・説明・モード・操作方式 `select`/`button`・対象ロール・専用ID・`revision`）と、選択されたロールの付け外し計画、再投稿・編集・削除 | `rolepanel_panels` | `cogs/rolepanel/` / Web | 専用IDはギルド内で一意（採番はトランザクション内の `MAX+1`）。検索は `(guild_id, short_id)` の複合条件。ロールの付け外し自体は Discord 側。`plan_toggle` で複数選択を一括処理。`update_panel` は `expect_revision`（整数の世代。旧クライアントの `updated_at` も可）で同時編集を検出する。ボタン式は 20 個まで |
| `services/verify.py` | 認証パネル（Verify）の設定（opt-in 既定 OFF・認証方式 `button`/`math`/`web`・投稿先・認証済みロール・任意の未認証ロール・タイトル/説明）と、計算問題の出題・照合、Web 認証の短命・1 回限りのトークンと待ち行列 | `verify_settings` / `verify_challenges` / `verify_web_requests` | `cogs/verify.py` / `web/`（機能設定の認証画面・Web 認証ページ） | Discord 非依存。`get_settings` は未保存なら既定値（`enabled=False`）を返し書き込まない。`save_settings` は `expect_updated_at` で同時編集を検出し、認証済み/未認証ロールの同一指定を拒否。`set_enabled` / `set_panel_message` は条件付き UPDATE。計算問題は `make_problem`（純粋関数）で作り、`submit_answer` が正解・不正解（3 回で上限）・期限切れ（10 分）を 1 つのトランザクションで判定して出題を消す。Web 認証は HMAC-SHA256 署名の `v1.<payload>.<署名>` トークンを 10 分・1 回限りで発行し、DB には SHA-256 のハッシュだけを保存する（IP・端末情報は持たない）。Web 認証ページは `reserve_web_token` で 1 件だけ予約（`claimed_at`・同時送信は 1 件のみ）し、認証成功で `finalize_web_token`、失敗で `release_web_token` して同じリンクで再試行できる。`consume_web_token` は条件付き DELETE で 1 回だけ消費する旧来の口。`issue_web_request` は 30 日を過ぎた行と 1 ギルド 500 件を超えた古い行を掃除する。危険な権限・Bot 階層・チャンネル上書き・予約ロールの検証は Cog（`cogs/ui.py`）と Web（`services/role_validation.py`）が行い、この層は Discord の型を持たない |
| `services/tempvoice.py` | 自動ボイスチャンネル（Temp Voice）の設定（opt-in 既定 OFF・ハブ VC・カテゴリ・パネル投稿先・部屋名テンプレート・人数制限・同時部屋数の上限・空室の自動削除・起動時の孤児掃除）と、いま生きている部屋の記録（部屋主・パネルの位置・ロック/非表示）。部屋名の生成・上限判定・次の部屋主の選び方は純粋関数 | `tempvoice_settings` / `temp_voice_channels` | `cogs/tempvoice/` / `web/`（機能設定の自動ボイス画面） | Discord 非依存。`temp_voice_channels` は `(guild_id, owner_id)` の一意索引で 1 人 1 部屋を DB でも守る。`remove_room()` は行を消せた 1 回だけ `True` を返すが、**呼ぶのは Discord の削除が成功（または NotFound）したことを確かめてから**（消せない部屋の記録を先に消さない）。`claim_owner()` は条件付き UPDATE で同時押しに 1 人だけ勝たせる。`save_settings` は `expect_updated_at` で同時編集を検出 |
| `services/welcome.py` | 入退室メッセージ・Embed タイトル/カラー・自動ロールの設定とプレースホルダー置換 | `welcome_settings` | `cogs/welcome.py` / Web | `{user}` `{mention}` `{server}` `{count}`。Web の保存は `updated_at` を revision として使い、画面を開いた後に他の人が保存していたら上書きしない |
| `services/tickets.py` | チケットパネル（タイトル・説明文・サポートロール）・チケット状態・連番・担当者の決定/解除・会話ログ（Transcript）・チャンネル名 | `ticket_panels` / `tickets` | `cogs/tickets/` / Web | 1 人 1 件の重複制限・担当の付け外し・`force` で管理者解除・パネルの照会（`get_panel` / `get_panel_by_channel` / `list_panels`）は `db.read()` で他のタスクの未コミット行を見ない・タイトル/説明文は `clean_title` / `clean_description` で検証（`clean_title` は空なら既定のタイトルを返し、`clean_description` は空文字を返す＝表示時に `panel_text` が既定の案内文を使う）。送信先の公開チェックは Cog 側（`cogs/ui.py` の `private_log_channel_problem`）で送信の直前に再確認する  診断用に `list_all_panels()`（一覧の上限を掛けずにすべて返す）も持つ（51 件以上のパネルを「投稿なし」と誤判定しない）。 |
| `services/polls.py` | 投票の作成・投票（単一/複数）・自分の投票確認・取り消し・集計・自動締切（`ends_at`） | `polls` / `poll_votes` | `cogs/polls.py` / Web | 選択肢は最大 5 個（`a`〜`e`）。`duration` 付きは期限で自動締切 |
| `services/reminders.py` | リマインダーの登録・一覧・取消・期限判定・送信済み記録・DM 指定・スヌーズ・完了 | `reminders` | `cogs/reminders.py` / Web | スヌーズは既存の完了と新規作成を 1 トランザクションで行う |
| `services/announce.py` | 定期アナウンス（毎日・毎週の決まった時刻に自動投稿）の設定・予定計算・冪等キー — 時刻は IANA タイムゾーンで解釈し UTC で保存（夏時間も毎回計算し直す）。作成・変更・削除・ON/OFF・期限到来の取得・「その回」の送信権の確保（`claim_slot`）・送信/失敗の記録 | `announcements` | `cogs/announce.py` / `web/`（機能設定の定期アナウンス画面） | Discord 非依存。作成しただけでは OFF（明示 opt-in）。`last_slot`（回の UTC 時刻）を条件付き UPDATE で確保するため、再起動・ループの重複・Web からの同時操作でも同じ回を二度投稿しない。`due()` は表示・送信対象の列挙で `db.conn` を使い、実際の送信権は `claim_slot()`（`enabled = 1`・期待した `next_run_at`・設定の世代 `revision` を条件にする）の条件付き UPDATE で確定する。設定を変えるたびに `revision` を +1 し、送信できた回は `mark_sent()`（`last_slot` / `last_sent_slot` / `revision` 条件。同じ回は二度数えない）、失敗は `mark_error()`（`next_run_at` / `last_slot` / `revision` 条件）で記録するので、本文・見出し・名前だけの編集の後でも古い送信の結果が新しい設定を上書きしない |
| `services/tags.py` | サーバーごとのカスタムタグ（登録・取得・一覧・削除・利用回数・変数展開） | `tags` | `cogs/tags.py` / `web/`（機能設定のタグ画面） | `{user}` `{mention}` `{server}` `{channel}`。Web からの上書き・削除は Bot の `/tag` と同じく「登録者本人か `manage_messages`」だけ。削除は `delete_tag(expected_author_id=...)` の条件付き DELETE で、読んでから消すまでに上書きされていたら消さない |
| `services/autoresponder.py` | キーワード自動応答の設定（既定 OFF・クールダウン・除外/許可ロール・除外チャンネル・`revision`）とルール（完全一致/部分一致/前方一致/安全な正規表現）の登録・変更・削除・照合・変数展開・ヒット数 | `autoresponder_settings` / `autoresponder_rules` | `cogs/autorespond.py` / `web/`（機能設定の自動応答画面） | Discord 非依存。正規表現は `services/ngword.py` の ReDoS 静的検査（`validate_regex` / `regex_safety_problem`）を再利用し、保存済みのパターンも照合時に再確認する。照合は 1 メッセージにつき最初に一致した有効な 1 ルールだけ。変数は `{user}` `{mention}` `{server}` `{channel}` を 1 回だけ展開し、展開後は Discord の 1 メッセージ上限（2000 文字）に収める。照合は NGワードと同じ 2000 文字上限で切り、正規化は 1 メッセージにつき種類ごとに 1 回だけ行う。`revision` は設定・ルールを変えるたびに +1（変わらない保存では進めない）。クールダウンは 0〜3600 秒にクランプ |
| `services/afk.py` | AFK（離席中）状態の保存・取得・解除・離席中のメンション件数・解除時のサマリー | `afk_states` | `cogs/afk.py` / Web | 解除時に直前の状態を返す |
| `services/giveaway.py` | 抽選の作成・参加・参加の取り消し・期限判定・締切・開催中の編集・当選者決定・再抽選（既当選者除外） | `giveaways` / `giveaway_entries` | `cogs/giveaway.py` / `web/`（機能設定の抽選画面。投稿・締切・再抽選は `bot_bridge` の `giveaway.*` で Cog の処理を呼ぶ） | 必須ロール・当選確率・`winner_ids`。開始は `create(ended=True)` の**準備中**で登録し、描画に成功したら `activate()` で開催中にする（準備中は `due()` の対象外なので、描画に失敗して削除にも失敗しても「0 人当選の締切」が走る孤児を残さない）。後始末は `remove()` / `finish()` |
| `services/event.py` | イベント募集（RSVP）: ギルド設定（ON/OFF・既定のリマインド・タイムゾーン・`revision`）・イベントの作成/編集/締切/中止・参加状態（`going` / `maybe` / `waitlist`）と定員超過のキャンセル待ち・古い順の自動繰上げ（`promoted`）・開始前リマインドの期限判定と 1 回だけの送信権（`claim_reminder`）・開始時刻の自動締切（`close_due`） | `event_settings` / `events` / `event_rsvps` | `cogs/event.py` / `web/routes/event.py`（`main.web_action` の `event.create` / `event.close` / `event.cancel` / `event.remind`） | Discord 非依存。既定 OFF。開始日時はギルドのタイムゾーン（既定 `Asia/Tokyo`）で解釈して UTC の ISO 8601 で保存し、比較は aware な datetime で行う。定員 0 は無制限（1〜100 人）。中止・締切・開始時刻経過・無効化後の新規参加は拒否（取り消しだけは無効化後も可）。1 イベント×1 人 1 行（`event_rsvps` の主キー）。`revision` で Web とコマンドの同時編集を検出 |
| `services/tools.py` | サイコロ・候補選択・コイントス・Embed 内容の検証 — 純粋関数 | なし | `cogs/tools.py` / Web | Discord 非依存 |
| `services/info.py` | DB 応答時間・処罰件数の集計・稼働時間の表示 | `punishments`（読取） | `cogs/info.py` / Web | `/ping` `/userinfo` 用 |


## テーブル対応（スキーマ v46・86 テーブル）

| テーブル | 所有サービス | 用途 |
| --- | --- | --- |
| `schema_version` | `services/database.py` | スキーマのバージョン管理 |
| `guild_settings` | `services/guild_settings.py` | ギルド単位の設定（プリセット・ドライラン・ログ CH・ロール・数値上書き・パニック時の Incident Actions の opt-in 設定・Anti-Nuke 追加トリガーの検知/自動処罰スイッチ） |
| `heat_state` | `services/heat.py` | ユーザーごとの Heat と最終更新時刻 |
| `ai_usage_cycles` | `services/ai_moderation.py` | 月次サイクルの確定消費（入力トークン・概算 USD・停止時刻） |
| `ai_reservations` | `services/ai_moderation.py` | 通信中の仮予約（`reserved` → 条件付き UPDATE で実精算、期限切れ・起動時に回収） |
| `ai_detections` | `services/ai_moderation.py` | AI 判定の記録（スコア・カテゴリ・確信度・帯・処置・応答モデル・トークン数。本文は保存しない） |
| `audit_log_config` | `services/logging.py` | ギルドごとの詳細監査ログ設定（ON/OFF・送信先・除外 CH・本文記録・追加で記録するイベント種別 `event_categories`・保持日数・最終変更者・直近の警告と DM 送信時刻） |
| `audit_log_events` | `services/logging.py` | 監査イベント（種別・実行者・対象・チャンネル・メッセージ ID・本文は opt-in 時のみ・詳細 JSON・作成時刻） |
| `level_config` | `services/levels.py` | ギルドごとのレベル設定（ON/OFF・クールダウン・除外 CH・通知先・XP 範囲・最終変更者） |
| `level_users` | `services/levels.py` | 利用者ごとの累計 XP・レベル・メッセージ数（ギルド＋ユーザーが主キー） |
| `level_rewards` | `services/levels.py` | レベルに紐づく報酬ロール（ギルド＋レベルが主キー） |
| `level_pending_rewards` | `services/levels.py` | 付与待ちの報酬ロール（ギルド＋ユーザー＋レベル。付与・断念で削除、試行回数を持つ） |
| `bot_guard_events` | `services/bot_guard.py` | 不正な Bot 追加・外部 Bot/Webhook の違反履歴（種別・実行者・対象 ID・チャンネル・メッセージ・ドライラン・作成時刻）。メッセージ ID はギルド内で一意（同じ投稿・編集を二重に数えない） |
| `sticky_config` | `services/sticky.py` | ギルドごとのスティッキー設定（ON/OFF・デバウンス・再投稿間隔の下限・最終変更者） |
| `sticky_messages` | `services/sticky.py` | チャンネルごとの固定メッセージ（本文・一時停止と理由 `paused_reason`・送信中の印 `pending_since` と送信した本文 `pending_content`・貼ってあるメッセージ ID・投稿回数・作成/更新者） |
| `sticky_role_settings` | `services/sticky_roles.py` | ギルドごとのスティッキーロール設定（ON/OFF・対象モード・対象ロール・除外ロール・保持日数・最終変更者） |
| `sticky_role_snapshots` | `services/sticky_roles.py` | 退出したメンバーの保存済みロール（ギルド＋ユーザーが主キー・ロール ID の JSON・保存時刻・期限 `expires_at`）。期限切れと上限超過は保存時と定期タスクで消す |
| `temp_role_settings` | `services/temp_roles.py` | ギルドごとの期限付きロール設定（既定 OFF の `enabled`・最大期間 `max_days`（1〜365 日）・`revision`・最終変更者） |
| `temp_roles` | `services/temp_roles.py` | 期限付きロールの付与記録（ギルド・ユーザー・ロール・付与者・付与/期限時刻・状態 `active`/`revoked`/`failed`・失敗回数・再試行時刻・失敗理由）。有効な `(guild_id, user_id, role_id)` は一意 |
| `ngword_settings` | `services/ngword.py` | ギルドごとの NGワードフィルタ設定（ON/OFF・処置・除外ロール/チャンネルの JSON・最終変更者）。行が無ければ既定 OFF として扱う |
| `ngword_entries` | `services/ngword.py` | 登録した単語・フレーズ・正規表現（種類・表示用の原文・照合キー `match_key`・作成者）。`(guild_id, kind, match_key)` が一意 |
| `ngword_automod` | `services/ngword_automod.py` | ギルドごとの Discord AutoMod 同期（自動同期 ON/OFF・Bot が作成した専用ルールの ID・最終同期/試行時刻・同期済み件数・スキップ件数と理由の JSON・最終エラー・設定の世代 `updated_at`・最終変更者）。行が無ければ自動同期 OFF・ルール未作成として扱う |
| `starboard_config` | `services/starboard.py` | ギルドごとのスターボード設定（ON/OFF・転載先チャンネル・絵文字・しきい値・最終変更者） |
| `starboard_channels` | `services/starboard.py` | 転載対象として明示許可されたチャンネル（ギルド＋チャンネルが主キー。許可した人・時刻） |
| `starboard_stars` | `services/starboard.py` | 誰がどのメッセージに付けたスターか（ギルド＋メッセージ＋ユーザー＋絵文字＋リアクションの種類が主キー。集計は人を重複なく数える） |
| `starboard_entries` | `services/starboard.py` | 1 メッセージの転載記録（ギルド＋メッセージが主キー。転載先と転載メッセージ ID・スター数・所有トークン `claim_token`・試行時刻 `attempt_at` と試行時の転載先 `pending_channel_id`。`board_message_id` が NULL の間は送信中） |
| `counter_config` | `services/counters.py` | ギルドごとの統計カウンター設定（ON/OFF・更新間隔（秒・既定 900・最短 600）・同時編集の世代 `revision`・最終変更者） |
| `stat_counters` | `services/counters.py` | 登録済みのカウンター（ギルド＋チャンネルが一意。種類・テンプレート・有効/自動停止・直近の値/名前/確認時刻/編集時刻・エラー・連続失敗回数・作成者） |
| `invite_tracker_settings` | `services/invites.py` | ギルドごとの招待トラッカー設定（ON/OFF（既定 0）・ログ通知チャンネル（任意）・`fake_days`（既定 1・1〜30）・`new_account_days`（既定 7・0〜90、0 で無効）・`baseline_untrusted`（取得失敗や OFF の間の使用数を帰属に使わないための印）・同時編集の世代 `revision`・最終変更者） |
| `invite_cache` | `services/invites.py` | ギルドの招待コードごとの最後の `uses` と招待者・種類（一時招待か・最大使用数・有効期間・チャンネル）。キャッシュとの差分で使われた招待を特定する |
| `invite_uses` | `services/invites.py` | 参加 1 件ごとの記録（参加者・招待コード・招待者・`resolution`（`invite` / `vanity` / `unknown`）と理由 `resolution_detail`・新規アカウントの参考フラグ・状態（`regular` / `left` / `fake`）・参加/退出時刻）。部分索引 `idx_invite_uses_active (guild_id, user_id) WHERE state = 'regular'` で在籍中の記録を 1 人 1 件に保つ |
| `punishments` | `services/moderation.py` | 警告・処罰履歴（`message_id` で確認メッセージと紐づけ） |
| `warn_rules` | `services/warn_escalation.py` | 警告の累積ルール（ギルド＋しきい値が一意。対象期間 `window_days`（0 は全期間）・処置 `action`・タイムアウトの長さ・理由・ON/OFF・発動回数・最終発動・設定の世代 `revision`・作成/更新者） |
| `warn_rule_firings` | `services/warn_escalation.py` | 発動の記録（ギルド＋ルール＋ユーザーが一意＝同じ段階を二度発動しない。`claimed` → `applied`（実行済み）/ `skipped`（見送り・恒久）/ `failed`（処置が飛んでいないことが確実な失敗）/ `uncertain`（結果不明・自動再試行禁止・手動確認）と理由。`failed` は部分索引の対象外で次の警告で 1 回だけやり直す。`uncertain` は同じ段階を二度確保できず、スタッフが Discord 側（タイムアウト・退出・BAN の有無）や `/history` で確認してから手で対応する） |
| `radar_settings` | `services/defense_radar.py` | ギルドごとの防衛レーダー設定（`enabled`（既定 0）・`shadow_mode`（既定 1）・プリセット・除外ロール・ログチャンネル・通知先メンター・猶予時間・シグナル別の重みと ON/OFF・カテゴリ上限・設定の世代 `revision`・更新者） |
| `radar_bands` | `services/defense_radar.py` | バンド（低 / 中 / 高）の設定（ギルド＋バンドが主キー。有効/無効・しきい値・動作 `log_only` / `queue` / `extra_verify` / `quarantine` / `timeout`・継続時間・自動解除・Mod 承認・通知先。キック / BAN は持たない） |
| `radar_incidents` | `services/defense_radar.py` | 参加 1 件（時間窓）のインシデント（ギルド＋ユーザー＋時間窓が一意。スコア・バンド・状態 `open` / `approved` / `dismissed`・キューに入れたか・シャドウ時の値・動作・生の事実 `facts`・根拠 `signals`・フィードバック・キューのメッセージ ID） |
| `radar_evidence` | `services/defense_radar.py` | インシデントの根拠（1 行 1 シグナル。点数・説明・出典・有効期限）。時間減衰を反映した点数をインシデントへ書き戻す |
| `radar_join_events` | `services/defense_radar.py` | 直近の参加記録（ギルド＋ユーザー＋参加時刻が一意。アカウント年齢・同時参加数などの**生の事実**を持ち、Web のシミュレーションが新しい重みを当て直す。30 日で掃除） |
| `radar_releases` | `services/defense_radar.py` | 時間付きの隔離（`auto_release`）の解除予定（ギルド・インシデント・対象・ロール・解除時刻・状態 `pending` / `done` / `skipped` / `failed` / `superseded`）。再起動しても期限到来分を拾って解除する |
| `radar_audit_logs` | `services/defense_radar.py` | 防衛レーダーの監査ログ（設定変更・キューの判断。実行者・概要・変更点） |
| `radar_network_settings` | `services/defense_radar_network.py` | 共有ネットワークのギルド別 opt-in 設定（受信/送信とも既定 0・同意版・上限・最小確認サーバー数） |
| `radar_network_signals` | `services/defense_radar_network.py` | 匿名化共有シグナル（`source_hash`・カテゴリ・重大度・確信度・状態・有効期限 TTL） |
| `radar_network_appeals` | `services/defense_radar_network.py` | 共有シグナルへの異議申立て（`pending` / `accepted` / `rejected`・裁定者・メモ） |
| `radar_network_audit_logs` | `services/defense_radar_network.py` | 共有ネットワークの監査ログ（同意・送信・撤回・異議判断） |
| `suggestion_settings` | `services/suggestions.py` | ギルドごとの匿名目安箱設定（投稿先・ログ先・自動スレッド・匿名モード・連投クールダウン） |
| `suggestions` | `services/suggestions.py` | 匿名目安箱の投稿（本文・メッセージ/スレッド ID・投稿者 ID（監査/クールダウン用）・ステータス・運営メモ） |
| `suggestion_votes` | `services/suggestions.py` | 目安箱投稿への投票（投稿 ID＋ユーザー ID が主キー、`vote` = 1 / -1） |
| `detections` | `services/detections.py` | 荒らし検知ログ・誤検知解除（`released_at` / `released_by`） |
| `setup_sessions` | `services/setup_sessions.py` | `/setup` ウィザードの進行状態 |
| `setup_assets` | `services/setup_state.py` | `/setup` が作成したロール・チャンネルの記録（ギルド＋種別＋ID が主キー。名前ではなく **ID** で持ち、プリフライトで残っているかを確認する） |
| `setup_blocked` | `services/setup_state.py` | 部分適用で**保存できなかった項目と理由**（ギルド＋項目キーが主キー。`merge_blocked()` は今回扱った項目だけ置き換え、触っていない項目の理由は残す。`set_blocked()` だけがすべて置き換える。チェックリストに「要手動対応」として出す） |
| `view_states` | `services/view_state.py` | 永続 View の状態（`message.id` キー） |
| `backups` | `services/backup.py` | サーバー構成スナップショット（種別 `kind`・作成者・SHA-256 ハッシュ・payload 形式・ロール/チャンネル数・サイズ） |
| `backup_config` | `services/backup.py` | ギルドごとの定期自動保存の設定（ON/OFF・間隔・前回の自動保存/ハッシュ・前回の見送り理由・最終変更者） |
| `backup_restore_links` | `services/backup.py` | 安全モード復元で作った項目の対応（ギルド・バックアップ・種別 `role`/`channel`・バックアップ上の ID → 実際の ID）。再実行で同じ項目を既存として扱う（バックアップを削除すると一緒に消える） |
| `lockdowns` | `services/lockdown.py` | 緊急ロックダウンの復旧情報（有効なものはギルドごとに 1 件）と、そのロックダウンで Moriq が設定した Incident Actions（招待の一時停止・DM 制限）の記録 `incident_actions` |
| `channel_guards` | `services/slowmode.py` | 分散スパム検知時の一時スローモード（元の秒数・設定した秒数・発動中フラグ・復元予定時刻・最終発動時刻） |
| `rolepanel_panels` | `services/rolepanel.py` | ロールパネルの設定（メッセージ ID キー・専用ID `short_id` はギルド内で一意・`style`＝`select`/`button`・`revision`＝楽観ロックの世代） |
| `welcome_settings` | `services/welcome.py` | ギルドごとの入退室メッセージ・Embed（タイトル/カラー）・自動ロール・有効フラグ |
| `verify_settings` | `services/verify.py` | ギルドごとの認証パネル設定（ON/OFF・方式・投稿先 `channel_id`・実際のパネル位置 `message_id` / `posted_channel_id`・認証済みロール・未認証ロール・タイトル/説明・最終変更者。1 サーバー 1 パネル） |
| `verify_challenges` | `services/verify.py` | 出題中の計算問題（ギルド＋ユーザーが主キー。問題文・正解・試行回数・出題時の設定の世代 `settings_version`・作成/期限時刻） |
| `verify_web_requests` | `services/verify.py` | Web 認証の待ちリクエスト（ギルド＋ユーザーが主キー。トークンの SHA-256 ハッシュ `token_hash`・発行時の設定の世代 `settings_version`・発行時刻 `requested_at`・リンクの有効期限 `expires_at`・処理中の予約時刻 `claimed_at`。生のトークン・IP・端末情報は保存しない） |
| `tempvoice_settings` | `services/tempvoice.py` | ギルドごとの自動ボイスチャンネルの設定（ON/OFF・ハブ VC・作成先カテゴリ・コントロールパネルの投稿先・部屋名テンプレート・既定の人数制限・同時部屋数の上限・空室の自動削除・起動時の孤児掃除・最終変更者） |
| `temp_voice_channels` | `services/tempvoice.py` | いま生きている自動ボイスチャンネル（チャンネル ID キー・部屋主・ハブ VC・パネルのチャンネル/メッセージ ID・部屋名・人数制限・ロック/非表示・ロック前に控えた権限 `saved_overwrites`。`(guild_id, owner_id)` に一意索引） |
| `ticket_panels` | `services/tickets.py` | チケットパネルの設定（タイトル `title`・説明文 `description`・サポートロール・カテゴリ・事前フォームの質問 `form_questions`（JSON 配列・最大 5 問）・楽観ロックの `revision`）と連番 |
| `tickets` | `services/tickets.py` | チケット（チャンネル・作成者・状態・終了情報・担当者 `claimed_by` / `claimed_at`・最終活動時刻 `last_activity_at`・自動クローズの事前通知時刻 `autoclose_warned_at`・自動クローズの進行状態 `autoclose_state` (`closing` / `pending_delete`)・予約時刻 `autoclose_claimed_at`・スキップ後の再試行時刻 `autoclose_retry_at`・事前フォームの回答 `form_answers`（JSON 配列）） |
| `ticket_autoclose_settings` | `services/tickets.py` | ギルドごとのチケット自動クローズ設定（ON/OFF・無反応とみなす時間 `inactivity_hours`・猶予 `grace_hours`・楽観ロック用の `revision`・最終変更者。既定は OFF） |
| `ticket_web_reply_settings` | `services/tickets.py` | ギルドごとの Web 返信設定（ON/OFF `enabled` 既定 0＝OFF・楽観ロック用の `revision`・最終変更者）。有効なギルドだけが Web ダッシュボードからチケットへ返信できる |
| `polls` | `services/polls.py` | 投票の設定（メッセージ ID キー・自動締切 `ends_at`） |
| `poll_votes` | `services/polls.py` | 投票 1 件（メッセージ・ユーザー・選択肢） |
| `reminders` | `services/reminders.py` | リマインダー（期限・送信済み・取消・DM 指定 `dm`・完了 `completed_at`・通知 `message_id`・再試行 `next_attempt_at`） |
| `announcements` | `services/announce.py` | 定期アナウンス（ギルド＋名前が一意）。投稿先・予定（`daily 09:00` / `weekly mon 09:00`）・タイムゾーン・見出し・本文・ON/OFF・次回 `next_run_at`（UTC）・送信済みの回 `last_slot`（回の UTC 時刻の冪等キー）・送信を記録した回 `last_sent_slot`（同じ回の二重計上を防ぐ）・最終送信・送信回数・前回のエラー・設定の世代 `revision`（作成時 1・設定編集で +1）・作成/更新者 |
| `tags` | `services/tags.py` | サーバーごとのタグ（ギルド＋名前が主キー） |
| `autoresponder_settings` | `services/autoresponder.py` | ギルドごとの自動応答設定（ON/OFF 既定 OFF・クールダウン秒数・除外ロール/チャンネル・許可ロールの JSON・楽観ロックの `revision`・最終変更者） |
| `autoresponder_rules` | `services/autoresponder.py` | 自動応答の 1 ルール（トリガー種別・表示用の `trigger`・照合用の `match_key`・返信本文・有効フラグ・返信回数 `hits`・作成/更新者。`(guild_id, trigger_type, match_key)` は一意） |
| `afk_states` | `services/afk.py` | ギルドごとの AFK 状態（離席中のメンション件数 `mention_count`） |
| `giveaways` | `services/giveaway.py` | 抽選（メッセージ ID キー・締切・終了フラグ・必須ロール `required_role_id`・当選履歴 `winner_ids`） |
| `giveaway_entries` | `services/giveaway.py` | 抽選の参加者 |
| `event_settings` | `services/event.py` | ギルドごとのイベント募集設定（既定 OFF の `enabled`・既定のリマインド `reminder_minutes`（0〜1440 分・既定 15）・入力の開始日時を解釈するタイムゾーン `timezone`（既定 `Asia/Tokyo`）・同時編集の世代 `revision`・最終変更者） |
| `events` | `services/event.py` | イベント（ギルド・チャンネル・募集メッセージ `message_id`（一意・NULL 許容）・主催者・タイトル・説明・開始日時（UTC）・定員（0 = 無制限）・リマインド分・リマインド進捗 `reminder_sent_count`（分割送信で先頭から送り終えた人数）・表示未反映の印 `display_pending`・状態 `open`/`closed`/`cancelled`・リマインド送信時刻 `reminded_at`・締切/中止時刻と中止した人・同時編集の世代 `revision`） |
| `event_rsvps` | `services/event.py` | イベントごとの参加状態（イベント＋ユーザーが主キー・`going` / `maybe` / `waitlist`・作成/更新時刻）。キャンセル待ちの順番は `created_at`（並んだ時刻。新しく待ち行列へ入ったら更新）の古い順 |
| `dashboard_audit_logs` | `services/dashboard.py` | Web ダッシュボードからの設定変更監査ログ |
| `command_stats` | `services/command_stats.py` | コマンド実行の日別集計（成功 / 失敗） |
| `web_sessions` | `services/sessions.py` | Web ダッシュボードのセッション本体（ギルド一覧・アクセストークン・CSRF・有効期限） |
| `app_meta` | `services/sessions.py` | アプリ全体の設定値（`SESSION_SECRET` 未設定時に生成する署名鍵のうち、鍵ファイルを書けない環境でのフォールバック保存。旧版の鍵はファイルへ移行して削除） |

---

## サービス詳細

## services/database.py — DB 接続

- **機能概要**: SQLite への非同期アクセスをまとめる唯一の入口。接続時の PRAGMA、スキーマのマイグレーション、トランザクション、`VACUUM INTO` によるバックアップを提供する。
- **利用元**: 全 Cog / Web。
- **扱うテーブル**: 全テーブル、`schema_version`。

### 公開関数

| 関数 / プロパティ | 説明 |
| --- | --- |
| `Database(path)` | DB パスを指定して生成 |
| `await connect()` | ディレクトリ作成 → 接続 → WAL / `busy_timeout` / `foreign_keys` → マイグレーション |
| `await close()` | 接続を閉じる |
| `conn` | `aiosqlite.Connection`（未接続なら例外） |
| `connected` | 接続済みかどうか |
| `await schema_version()` | 現在のスキーマバージョン（v46。最新は `services/database.py` の `SCHEMA_VERSION`）
| `await pragma(name)` | PRAGMA の値を文字列で取得 |
| `await backup_to(path)` | WAL 中の DB を 1 ファイルへ複製 |
| `transaction()` | 接続単位で排他した書き込みトランザクション。`async with db.transaction() as conn:` で `BEGIN IMMEDIATE` 〜 `commit()` / `rollback()` を 1 本のロックで直列化する（内部で `commit()` するサービス関数の書き込みは巻き戻せない点に注意） |
| `await write(sql, params)` | 1 文だけの書き込みを、他サービスのトランザクションと排他して実行する |
| `read()` | 書き込みと排他した読み取り。`async with db.read() as conn:` で、他のコルーチンの**未コミットの書き込み**（あとで rollback されうる値）を見ずに読む。判断に使う読み取りに使う。トランザクションを開いた本人のタスクはその接続をそのまま使い、同じタスクのネストはロックを取り直さず、トランザクション中の**子タスク**からは停止を避けるため `RuntimeError` にする |

- `pragma()` / `schema_version()` / `backup_to()` は `transaction()` の中から呼ぶと、ロック待ちで止まらず即 `RuntimeError` になる（コミット後に呼ぶ）。
- トランザクションの所有者は contextvar で子タスクにも伝わるため、`transaction()` の中で作った子タスクから DB を書きに行っても即 `RuntimeError` になる。

## services/tuning.py — 既定値の集約

- **機能概要**: 既定値を 1 か所に集約する。Heat 配点・減衰・標準しきい値・プリセット倍率、スパム判定しきい値、段階的処置の長さ、レイド / JoinGate / Anti-Nuke の閾値、隔離ロールの設定、運用上の上限など。
- **利用元**: 全サービス。
- **扱うテーブル**: なし。
- **備考**: 数値は **SPEC 9.4・第 11 章 #1/#3/#13 で確定**（2026-12-18。決定履歴参照）。変更するときはこのファイル・テスト・SPEC 9.4 の表を同時に更新する。ギルドごとの上書き（`overrides`）は Web と `/setup` の数値詳細 Modal から行える。
- `DANGEROUS_ROLE_PERMISSIONS`: パネル・自動ロール・隔離ロールで利用者に付与させない権限（`administrator` / `manage_*` / `kick` / `ban` / `moderate_members` / `mute_members` / `deafen_members` / `move_members` / `view_audit_log` / `create_instant_invite` / `mention_everyone` など）。追加したら `services/role_validation.py` の `PERMISSION_BITS` にも同じ名前を足す（テストが一致を検査する）。

## services/guild_settings.py — ギルド設定

- **機能概要**: ギルド設定の取得・部分更新（upsert）・存在確認・削除。
- **利用元**: `cogs/setup/` / `cogs/admin/` / `cogs/antiraid/` / Web。
- **扱うテーブル**: `guild_settings`。
- `GuildSettings.admin_role_set` / `exempt_role_set` は `@everyone`（= ギルド ID）を除いたロール集合。モデレーター判定はこちらを使う。

### 公開関数

| 関数 | 説明 | 主な引数 / 戻り値 |
| --- | --- | --- |
| `get_settings(db, guild_id)` | 設定を取得（未保存なら既定値、DB へは書かない） | `Database, int` → `GuildSettings` |
| `has_settings(db, guild_id)` | 設定行が存在するか | `Database, int` → `bool` |
| `update_settings(db, guild_id, *, merge_overrides_flag, audit, **fields)` | 部分更新（upsert）。未知キー・不正プリセット・プリセット合成後のしきい値不整合・ロールの重なり（管理者/除外/隔離 × 自動付与/パネル）は `ValueError`。`merge_overrides_flag` は数値上書きの部分更新、`audit` は同じトランザクションで監査行を追加 | → `GuildSettings` |
| `merge_overrides(current, partial)` | 数値上書きを既存値へ重ねる（`None` は解除） | → `dict` |
| `delete_settings(db, guild_id)` | 設定行を削除 | → `None` |

## services/logging.py — 詳細監査ログ

- **機能概要**: ギルド単位の詳細監査ログ設定（opt-in・送信先・除外チャンネル・本文記録・追加で記録するイベント種別 `event_categories`・保持日数）と、監査イベントの保存・保持期限のクリーンアップ。Discord の監査ログから実行者を選ぶ際の「厳密一致だけを採用する」判定も持つ。
- **利用元**: `cogs/logging.py` / Web（今後）。
- **扱うテーブル**: `audit_log_config` / `audit_log_events`。
- **既定**: すべて OFF（`enabled=False`・送信先なし・本文 OFF・保持 14 日）。設定されていないギルドは 1 行も作らない。

### 公開関数

| 関数 | 説明 | 主な引数 / 戻り値 |
| --- | --- | --- |
| `get_config(db, guild_id)` | 設定を取得（未保存なら既定値、DB へは書かない） | → `LoggingConfig` |
| `save_config(db, guild_id, *, updated_by, exclude_add, exclude_remove, expect_event_categories, **fields)` | 部分更新（upsert）。未知キー・ON なのに送信先未設定・保持日数 1〜30 外・真偽値でない `enabled` / `record_content`・不正な `event_categories` は `ValueError`。`expect_event_categories` は画面を開いたときの種別一覧で、トランザクション内の最新値と違えば上書きせず `ValueError`（古い Web フォーム対策）。除外の追加・解除は同じトランザクションで最新の一覧に反映。戻り値は（新設定, `{キー: {old, new}}`） | → `tuple[LoggingConfig, dict]` |
| `record_event(db, config, event, *, allow_disabled=False)` | イベントを 1 件保存。トランザクション内の**最新設定**で ON/OFF・追加種別（`event_category()`）の ON/OFF・本文・保持日数を判断し、OFF・送信先未設定・種別 OFF なら何も書かない。同じトランザクションで期限切れを削除 | → `int \| None`（イベント ID） |
| `redact_event(event, *, record_content)` | 本文 OFF のとき本文系の項目を落としたイベントを返す（保存・送信の両方で使う）— 純粋関数 | → `LogEvent` |
| `cleanup_expired(db, *, guild_id=None)` | 保持期限を過ぎた行を削除（起動時・定期タスク用） | → `int`（削除件数） |
| `set_warning(db, guild_id, message, *, cooldown_seconds)` | 警告文を常に最新へ更新し、オーナーへの DM を送るべきときだけ `True` | → `bool` |
| `count_events(db, guild_id)` | 保存中の件数 | → `int` |
| `select_audit_actor(candidates, *, action, target_id, happened_at, tolerance_seconds, count, complete)` | 監査ログ候補から、条件が厳密に一致した 1 件だけを採用。0 件・複数件・時刻のずれ・窓を読み切れなかった（`complete=False`）は `None`（推測しない）— 純粋関数 | → `dict \| None` |
| `resolve_audit_actor(candidates, *, action, target_id, happened_at, tolerance_seconds, count, complete, code)` | 上と同じ厳密一致 1 件を実行者として返し、未特定の理由（複数一致の件数・取得上限）を `ActorResolution.note` に添える。`code` は ID を持たない招待の招待コード照合 — 純粋関数 | → `ActorResolution(actor_id, actor_name, note)` |
| `normalize_event_categories(value)` / `describe_event_categories(categories)` | 追加イベント種別（`EVENT_CATEGORIES` = voice / thread / emoji / invite / nickname / scheduled_event）の検証（配列以外・未知の種別は `ValueError`）と日本語表示 — 純粋関数 | → `list[str]` / `str` |
| `classify_member_leave(candidates, *, target_id, happened_at, complete)` | 退出を「BAN 済み（on_member_ban が記録）→ キック→ 退出」の順で分類。退出の実行者は返さず、読み切れていない場合は `verified=False` — 純粋関数 | → `MemberLeave(kind, actor_id, actor_name, verified)` |
| `validate_retention(value)` / `retention_cutoff(days)` | 保持日数の検証（1〜30）と期限の境界（UTC ISO 8601）— 純粋関数 | → `int` / `str` |

- 公開定数: `MIN_RETENTION_DAYS=1` / `MAX_RETENTION_DAYS=30` / `DEFAULT_RETENTION_DAYS=14` / `AUDIT_ACTOR_TOLERANCE_SECONDS=3.0` / `EVENT_CATEGORIES` / `EVENT_CATEGORY_LABELS` / `EVENT_TYPE_CATEGORIES`。追加イベント種別は `event_categories`（既定 `[]`＝すべて OFF、既存ギルドは挙動不変）に保存し、`LoggingConfig.category_enabled()` と `event_category(event_type)` で判定する。記録トランザクション内と送信直前の両方で種別を再確認する。
- `discord` を import しない（`cogs/logging.py` が `guild.audit_logs()` を読んで辞書にそろえ、この層の判定に渡す）。

## services/levels.py — レベル・XP

- **機能概要**: ギルド単位のレベル設定（opt-in・クールダウン・除外チャンネル・通知・XP 範囲）、XP とレベルの計算、メモリバッファへの加算と一括書き込み、ランキング、報酬ロール。
- **利用元**: `cogs/levels.py` / Web（今後）。
- **扱うテーブル**: `level_config` / `level_users` / `level_rewards` / `level_pending_rewards`。
- **既定**: すべて OFF（`enabled=False`・クールダウン 60 秒・XP 15〜25・通知 OFF）。設定されていないギルドは 1 行も作らない。

### 公開関数

| 関数 | 説明 | 主な引数 / 戻り値 |
| --- | --- | --- |
| `xp_for_level(level)` / `level_for_xp(xp)` / `level_progress(xp)` | 累計 XP のしきい値（`25L²+75L`、最大 `MAX_LEVEL=1000`）と到達レベル、レベル内の進捗 — 純粋関数 | → `int` / `tuple[level, into, need]` |
| `should_award_xp(config, *, channel_id, parent_channel_id, is_bot, is_webhook, is_system, is_command)` | そのメッセージに XP を付与してよいかの判定（OFF・Bot/Webhook/システム・コマンド・除外 CH（スレッドは親））— 純粋関数 | → `bool` |
| `roll_xp(config, rng=None)` | 1 メッセージ分の XP を設定範囲（1〜100）から選ぶ — 純粋関数 | → `int` |
| `CooldownTracker()` | ギルド・ユーザーごとの最終加算時刻とクールダウン判定（`allow` / `clear_guild` / `prune`） | → `bool` / `int` |
| `validate_cooldown` / `validate_xp_range` / `validate_xp_amount` / `validate_level` | 設定値の検証（クールダウン 5〜3600 秒・XP 1〜100・XP 編集 0〜1,000,000・レベル 1〜1000）— 純粋関数 | → `int` / `tuple[int, int]` |
| `get_config(db, guild_id)` | 設定を取得（未保存なら既定値、DB へは書かない） | → `LevelConfig` |
| `save_config(db, guild_id, *, updated_by, exclude_add, exclude_remove, **fields)` | 部分更新（upsert）。未知キー・範囲外の値・真偽値でない `enabled` は `ValueError`。除外の追加・解除は同じトランザクションで最新の一覧に反映。戻り値は（新設定, `{キー: {old, new}}`） | → `tuple[LevelConfig, dict]` |
| `XPBuffer()` | ギルド・ユーザーごとの未確定 XP（`add` / `pending_xp` / `guild_pending` / `clear_user` / `clear_guild` / `drain` / `restore`）。上限 `MAX_BUFFERED_USERS` | → `XPBuffer` |
| `flush(db, buffer)` | バッファを 1 トランザクションで書き込み、レベルアップ（`LevelUp`）を返す。トランザクション内の最新設定で OFF のギルドは捨てる。失敗時はバッファを戻して例外 | → `list[LevelUp]` |
| `get_user` / `count_users` / `rank_position` | 利用者の記録・人数・順位（同点は同順位）。順位は他の利用者の未確定 XP も足して比較する | → `LevelUser` / `int` / `int` |
| `leaderboard(db, guild_id, *, page, per_page, pending)` | 未確定分を合算したランキング。戻り値は（ページの行, 総人数, 総ページ数） | → `tuple[list[LeaderboardEntry], int, int]` |
| `set_xp` / `add_xp` / `reset_user` / `reset_guild` | 管理者向けの XP 編集と削除（`add_xp` は 0 で下限クランプ。累計は `MAX_STORED_XP` まで保持し、既存の累計を切り詰めない）。`set_xp` / `add_xp` は変更前のレベルも返す | → `tuple[LevelUser, int]` / `bool` / `int` |
| `touch_config(db, guild_id, *, updated_by)` | 報酬・XP 編集・リセットなどの管理操作で `updated_by` / `updated_at` を更新（設定行が無ければ何もしない） | → `None` |
| `rewards` / `rewards_between` / `set_reward` / `remove_reward` / `count_rewards` | 報酬ロールの取得・設定（同じレベルは置き換え・以前のロール ID を返す）・削除 | → `list[RewardRole]` / `tuple[RewardRole, int \| None]` / `bool` / `int` |
| `pending_rewards` / `pending_reward_guilds` | 付与待ちの報酬（報酬が削除された行は除く）と、付与待ちが残っているギルド | → `list[PendingReward]` / `list[int]` |
| `finish_pending_reward` / `fail_pending_reward` / `cleanup_pending_rewards` | 付与完了・確定不適格で削除 / 一時的な失敗を数えて上限で断念（戻り値は試行回数と削除可否）/ 報酬が消えた孤児行の掃除 | → `bool` / `tuple[int, bool]` / `int` |

- 公開定数: `MAX_LEVEL=1000` / `MIN_COOLDOWN_SECONDS=5` / `MAX_COOLDOWN_SECONDS=3600` / `DEFAULT_COOLDOWN_SECONDS=60` / `DEFAULT_XP_MIN=15` / `DEFAULT_XP_MAX=25` / `MAX_EXCLUDED_CHANNELS=50` / `FLUSH_INTERVAL_SECONDS=20` / `LEADERBOARD_PAGE_SIZE=10` / `MAX_XP_AMOUNT=1,000,000`（管理者入力の上限） / `MAX_STORED_XP=1,000,000,000`（累計の保存上限） / `MAX_REWARD_ATTEMPTS=5`（報酬付与の再試行上限）。
- `discord` を import しない。報酬ロールの付与可否は `services/role_validation.reward_role_problem()` にサーバーのスナップショット（辞書）を渡して判定する。

## services/bot_guard.py — 不正 Bot 追加・外部 Bot/Webhook 監視

- **機能概要**: 不正な Bot 追加の許可判定、外部 Bot・Webhook 投稿から削除対象の強いシグナルを抽出、Webhook 本体の自動削除条件、実行者から剥離してよい危険権限ロールの判定（純粋関数）と、Bot 追加・Webhook 違反の履歴。
- **利用元**: `cogs/antiraid/` / Web（予定）。
- **扱うテーブル**: `bot_guard_events`。
- **既定**: ギルド設定はすべて OFF・許可リストは空（`guild_settings`。`services/guild_settings.py`）。
## services/starboard.py — スターボード

- **機能概要**: リアクション（既定 `⭐`）を集めたメッセージを、ギルドごとに指定した転載先チャンネルへ紹介するスターボードの設定・転載対象の許可・スター集計・転載記録。ギルドごとの明示 opt-in（既定 OFF）で、設定されていないギルドはリアクションを受けても 1 行も書かない。
- **利用元**: `cogs/starboard.py` / Web（今後）。
- **扱うテーブル**: `starboard_config` / `starboard_channels` / `starboard_stars` / `starboard_entries`。
- **既定**: OFF・絵文字 `⭐`・しきい値 3 個・転載対象の許可なし。ON には転載先（`board_channel_id`）が必要（無いまま ON にすると `ValueError`）。
- **安全側の考え方**: 転載対象は明示許可制で、転載先自身は許可から自動で外す。公開・非 NSFW かどうかの Discord 側の判定は Cog が行い、`channel_problem()` には真偽値だけを渡す（`discord` 非依存を保つ）。自己スター・Bot・不明な相手は `qualifies_reactor()` で数えない。

### 公開関数

| 関数 | 説明 | 主な引数 / 戻り値 |
| --- | --- | --- |
| `strong_signals(content, *, mention_count, everyone, own_invite_codes)` | 招待リンク・`@everyone`/`@here`・大量メンションだけを `GuardSignal` として返す（リンク・連投・絵文字では反応しない）— 純粋関数 | → `list[GuardSignal]` |
| `signal_rule(signals)` | 検知項目を `invite+everyone` のようなルール名にする — 純粋関数 | → `str` |
| `is_trusted_actor(*, actor_id, guild_owner_id, has_manage_guild, has_administrator, role_ids, admin_role_ids, exempt_role_ids)` | Bot を追加した実行者を正規とみなせるか。実行者不明（`actor_id is None`）は常に `False` — 純粋関数 | → `bool` |
| `role_is_below_target(*, position, role_id, other_position, other_role_id)` | Discord の並び順で下位か（position、同じなら **ID が大きいほど下位**）— 純粋関数 | → `bool` |
| `dangerous_role_ids_to_strip(roles, *, bot_position, bot_role_id)` | 剥離してよい危険権限ロールの ID。`@everyone`・`managed`・保護ロール（管理者/除外）・Bot 以上・危険権限なしは対象外 — 純粋関数 | → `list[int]` |
| `should_delete_webhook(*, allowed, hits, auto_delete_enabled, dry_run)` | Webhook 本体を削除するか（許可外・2 回以上の違反・ON・本番の 4 条件） — 純粋関数 | → `bool` |
| `record_event(db, *, guild_id, kind, target_id, actor_id, channel_id, message_id, detail, dry_run)` | Bot 追加・Webhook 違反を 1 件記録 | → `int`（イベント ID） |
| `count_events(db, *, guild_id, kind, target_id, window_hours)` | 直近の同じ対象の違反件数（ドライランの記録は数えない。再追加・繰り返し判定） | → `int` |
| `record_violation(db, *, guild_id, kind, target_id, actor_id, channel_id, message_id, window_hours)` | 違反の記録と件数確認を 1 トランザクションで行う。同じメッセージ（`guild_id` + `message_id`）は一意なので二重計上しない | → `tuple[event_id, hits, recorded]` |
| `has_message_event(db, *, guild_id, message_id)` | このメッセージが記録済みか（ドライランの予定表示用） | → `bool` |
| `set_event_detail(db, event_id, detail)` | 記録した違反の実際の処置（結果）を後から書く | → `None` |

- 公開定数: `STRONG_SIGNAL_KINDS` / `WEBHOOK_REPEAT_THRESHOLD=2` / `KIND_BOT_ADD` / `KIND_WEBHOOK` / `KIND_BOT_MESSAGE`。
- `discord` を import しない。キック・BAN・タイムアウト・ロール剥離・投稿/Webhook の削除は `cogs/antiraid/` の責務。
| `validate_threshold(value)` / `validate_channel_id(value)` | しきい値（1〜25 の整数）・チャンネル ID の検証 — 純粋関数 | → `int`（不正は `ValueError`） |
| `normalize_emoji(value)` / `emoji_key(value)` / `matches_emoji(configured, reaction)` | 絵文字の正規化（`<:name:id>` → `name:id`。空白・改行・長すぎる値は拒否）とリアクションとの比較 — 純粋関数 | → `str` / `bool` |
| `channel_problem(*, is_text, nsfw, everyone_can_view)` / `is_safe_target(...)` | 転載元にしてよいチャンネルかの判定（テキスト・非 NSFW・`@everyone` が閲覧可能）— 純粋関数 | → `str \| None` / `bool` |
| `qualifies_reactor(*, reactor_id, reactor_is_bot, author_id, bot_id)` | そのリアクションを数えてよいか（自己スター・Bot・不明は不可）— 純粋関数 | → `bool` |
| `clip_content(value, *, limit)` / `image_urls(attachments, *, limit)` | 転載する本文の長さ制限（既定 1,500 文字）と、添付から画像 URL だけを取り出す — 純粋関数 | → `str` / `list[str]` |
| `describe_change(key, values)` | 設定変更の 1 行日本語（結果表示・監査記録用） | → `str` |
| `get_config(db, guild_id)` / `has_config(db, guild_id)` | 設定の取得（未保存なら既定値、DB へは書かない） | → `StarboardConfig` / `bool` |
| `get_publish_state(db, guild_id, channel_id)` | 転載の可否を判断する状態（ON・転載先・絵文字・しきい値・転載対象の許可）を **1 文の SELECT** でまとめて読む（設定変更と食い違わない） | → `PublishState \| None` |
| `save_config(db, guild_id, *, updated_by, **fields)` | 部分更新（upsert）。未知キー・範囲外・真偽値でない `enabled`・転載先なしの ON は `ValueError`。転載先に指定したチャンネルは同じトランザクションで許可から外す。戻り値は（新設定, `{キー: {old, new}}`） | → `tuple[StarboardConfig, dict]` |
| `touch_config(db, guild_id, *, updated_by)` | 許可・解除などの管理操作で `updated_by` / `updated_at` を更新（行が無ければ OFF で作る） | → `None` |
| `list_allowed` / `is_allowed` / `allow_channel` / `disallow_channel` | 転載対象の一覧・判定・許可（転載先自身と上限 `MAX_ALLOWED_CHANNELS` は拒否）・解除 | → `list[int]` / `bool` |
| `add_star` / `add_stars` / `remove_star` / `count_stars` / `clear_stars` / `clear_stars_many` | スターの記録（通常・スーパーを `reaction_type` で分け、集計は人を重複なく数える）・まとめて記録・取り消し・集計・一括削除（絵文字単位・複数メッセージも可）。`add_star(require_channel_id=...)` は書き込みと同じトランザクションで設定を確かめる | → `bool` / `None` / `int` |
| `replace_stars(db, guild_id, source_message_id, users_by_type, emoji, *, require_channel_id)` | Discord のリアクションから数え直した結果で、そのメッセージのスター記録を置き換える（停止中に外された票を消す）。`require_channel_id` を渡すと書き込みと同じトランザクションで設定を確かめる | → `int`（置き換え後の人数。条件を満たさなければ `None`） |
| `get_entry` / `list_entries` / `count_entries` / `delete_entry` | 転載記録の取得・一覧（新しい順）・件数・削除 | → `StarboardEntry \| None` / `list[StarboardEntry]` / `int` / `bool` |
| `claim_post(db, guild_id, *, source_message_id, source_channel_id, author_id, star_count, now)` | 送信前の確保。未登録なら「送信中」の行を作り、**所有トークン**を返す。猶予（`CLAIM_STALE_SECONDS`＝300 秒）を過ぎた送信中は新しいトークンで取り直す（試行時刻と試行時の転載先は変えない） | → `str \| None` |
| `mark_attempt(db, guild_id, source_message_id, *, token, board_channel_id, now, reset)` | 送信を試みる直前に、試行時刻とそのときの転載先を記録する（再起動後の重複確認の基準）。`reset=False` は最も早い試行時刻を保ち、`reset=True` は前回の試行が解決済みのときに置き換える | → `bool` |
| `clear_attempt(db, guild_id, source_message_id, *, token)` | 送っていないことが確かなときに、試行の記録を取り消す（所有トークンの行だけ） | → `bool` |
| `complete_post(db, guild_id, source_message_id, *, token, board_message_id, board_channel_id, star_count)` / `release_claim(db, guild_id, source_message_id, *, token)` | 送信できた転載 ID の記録・失敗した確保の取り消し（どちらも所有トークンが一致したときだけ。古い送信が新しい確保を壊さない） | → `bool` |
| `set_entry_star_count(...)` | 転載済みのスター数の更新（転載の有無は変えない） | → `bool` |

- 公開定数: `DEFAULT_EMOJI="⭐"` / `DEFAULT_THRESHOLD=3` / `MIN_THRESHOLD=1` / `MAX_THRESHOLD=25` / `MAX_ALLOWED_CHANNELS=50` / `MAX_CONTENT_LENGTH=1500` / `MAX_IMAGES=4` / `CLAIM_STALE_SECONDS=300`。
- `discord` を import しない。エスケープ（`escape_mentions` / `escape_markdown`）と Embed の組み立ては Cog 側で行う。

## services/counters.py — サーバー統計カウンター

- **機能概要**: チャンネル名（ボイスチャンネル推奨）にメンバー数・人間のメンバー数・Bot 数・オンライン数・ブースト数・チャンネル数・ロール数を自動表示する機能の設定・カウンター管理・値の整形。ギルドごとの明示 opt-in（既定 OFF）で、OFF のギルドでは何もしない。1 ギルド最大 5 個・同じチャンネルは 1 個。
- **利用元**: `cogs/counters.py` / `web/routes/counters.py`。
- **扱うテーブル**: `counter_config` / `stat_counters`。
- **既定**: OFF・更新間隔 900 秒（15 分）・最短 600 秒（10 分）・最大 86400 秒（24 時間）。テンプレートは `{count}` を 1 つ以上含む 100 文字以内（改行・制御文字不可）。
- **レート制限**: Discord のチャンネル名編集は概ね 10 分に 2 回まで。値が変わったときだけ `channel.edit` を呼び、同じチャンネルへの編集は前回の編集から 10 分経つまで見送る（`edit_cooldown_remaining()`）。連続 3 回失敗したら自動停止（`enabled=0`・`auto_disabled=1`）。

### 公開関数

| 関数 | 説明 | 主な引数 / 戻り値 |
| --- | --- | --- |
| `validate_kind(value)` / `kind_label(kind)` | 種類（`members` / `humans` / `bots` / `online` / `boosts` / `channels` / `roles`）の検証・日本語名 | → `str` |
| `validate_template(value)` / `render_name(template, value)` / `sanitize_channel_name(value)` | テンプレートの検証（`{count}` 必須・100 文字以内・改行不可）と、値を桁区切りにしてチャンネル名（100 文字以内）に整形 — 純粋関数 | → `str` |
| `validate_interval_seconds(value)` / `validate_interval_minutes(value)` / `interval_minutes(seconds)` / `format_interval(seconds)` | 更新間隔の検証（秒・分）と表示 | → `int` / `str` |
| `channel_type_problem(channel_type)` / `stats_from_snapshot(snapshot)` | カウンターに使えるチャンネル種別か・Web の現在値プレビュー用にスナップショットから値を取り出す — 純粋関数 | → `str \| None` / `dict[str, int \| None]` |
| `edit_cooldown_remaining(counter, *, now)` | 同じチャンネルを次に編集してよいまでの残り秒数（0 なら編集可）— 純粋関数 | → `int` |
| `get_config` / `save_config` / `enabled_configs` | 設定の取得（未保存は既定値）・部分更新（`expected_revision` で同時編集を検出）・ON のギルド一覧 | → `CounterConfig` / `tuple[CounterConfig, dict]` / `list[CounterConfig]` |
| `list_counters` / `get_counter` / `count_counters` | カウンターの一覧・チャンネル指定の取得・件数 | → `list[Counter]` / `Counter \| None` / `int` |
| `add_counter` / `update_counter` / `set_counter_enabled` / `remove_counter` | 追加（上限・重複・入力検証）・変更・個別 ON/OFF（ON で失敗回数と自動停止をリセット）・削除。どれも `counter_config.revision` を +1 する | → `Counter` / `tuple[Counter, dict]` / `bool` |
| `mark_checked` / `mark_observed` / `mark_edited` / `mark_failure` | 更新結果の記録（変更なし・レート制限で見送り（確認時刻だけ更新）・編集成功（Discord が返した実際の名前を保存）・失敗）。`mark_failure()` は連続失敗回数を数え、上限で自動停止して `(Counter, 自動停止したか)` を返す | → `None` / `tuple[Counter \| None, bool]` |

- 公開定数: `MAX_COUNTERS_PER_GUILD=5` / `MIN_INTERVAL_SECONDS=600` / `DEFAULT_INTERVAL_SECONDS=900` / `MAX_INTERVAL_SECONDS=86400` / `MAX_TEMPLATE_LENGTH=100` / `MAX_NAME_LENGTH=100` / `MAX_CONSECUTIVE_FAILURES=3` / `KINDS` / `DEFAULT_TEMPLATES` / `SUPPORTED_CHANNEL_TYPES`。
- `discord` を import しない。チャンネル編集・権限判定・Embed・コマンドは Cog 側で行う。

## services/invites.py — 招待トラッカー（誰の招待で参加したか・招待者ランキング）

- **機能概要**: ギルドごとの設定（ON/OFF（既定 OFF）・ログ通知チャンネル・Fake 判定日数・新規アカウントの参考日数）、招待コードと `uses` のキャッシュ、参加 1 件の帰属判定と記録、退出時の `left` / `fake` 更新、招待者ランキング・集計・履歴リセットを扱う。**帰属は推測しない**（キャッシュ欠落・権限不足・レート制限・複数候補・一時招待の消失・招待者不明は `unknown` として理由を保存し、バニティ URL の使用数が増えたときだけ `vanity`＝招待者なしで記録する）。
- **利用元**: `cogs/invites.py`（`/invites` と参加/退出/招待イベント）/ Web（`web/routes/invites.py`）。
- **扱うテーブル**: `invite_tracker_settings` / `invite_cache` / `invite_uses`。
- **既定**: OFF・Fake 判定 1 日（1〜30 日）・新規アカウント 7 日（0〜90 日、0 で無効）。OFF のギルドでは何も取得せず・保存しない。ON/OFF を切り替えると `baseline_untrusted=1` にし、一覧から基準を作り直す（`replace_cache` か次の成功した参加）まで使用数の差分を帰属に使わない。

### 公開関数

| 関数 | 説明 | 主な引数 / 戻り値 |
| --- | --- | --- |
| `validate_fake_days(value)` / `validate_new_account_days(value)` | Fake 判定日数（1〜30 日）・新規アカウント日数（0〜90 日、0 で無効）の検証 | → `int` |
| `normalize_invite(raw)` / `detect_used_invite(cached, fresh, *, vanity_code)` | 招待辞書の正規化 / キャッシュと最新一覧の `uses` 差分から使われた招待を判定（純粋関数。差分が 1 件だけなら `invite`、バニティなら `vanity`、それ以外は理由付きの `unknown`） | → `dict \| None` / `Detection` |
| `is_new_account(account_created_at, *, new_account_days, now)` / `resolution_label` / `state_label` / `detail_label` | 新規アカウントの参考判定（純粋関数）と日本語ラベル | → `bool` / `str` |
| `get_config` / `save_config` / `enabled_configs` | 設定の取得（未保存は既定値）・部分更新（`log_channel_id` は未指定なら変更せず `None` で解除。`expected_revision` で同時編集を検出）・ON のギルド一覧 | → `InviteTrackerConfig` / `tuple[InviteTrackerConfig, dict]` / `list[InviteTrackerConfig]` |
| `list_cache` / `replace_cache` / `upsert_cached_invite` / `delete_cached_invite` | キャッシュの取得・一覧で置き換え（残っている招待の `uses` は `max(いまの値, 新しい値)` にして古い写しで下げない・`baseline_untrusted` を外す）・1 件の追加/更新（`on_invite_create`。`uses` は下げない）・削除（`on_invite_delete`） | → `list[CachedInvite]` / `int` / `bool` |
| `record_join(db, guild_id, *, user_id, ..., fresh_invites, vanity_code, fetch_detail, now)` | 参加 1 件を記録（無効なギルド・すでに在籍中の同じメンバーは `None`）。一覧を取得できなかったときは `fresh_invites=None` で理由付き `unknown`（キャッシュは触らず `baseline_untrusted=1`）。基準が信用できない（`baseline_untrusted`）ときは取得できた一覧で基準を作り直し `unknown`（`baseline_reset`／キャッシュが空なら `cache_miss`）にする。それ以外は差分で判定しキャッシュを置き換える | → `InviteUse \| None` |
| `record_leave(db, guild_id, user_id, *, now)` | 直近の在籍記録を 1 件だけ更新し、参加から `fake_days` 未満なら `fake`・それ以外は `left` にする（記録が無い・無効なギルドは `None`） | → `InviteUse \| None` |
| `find_latest_use` / `recent_uses` / `leaderboard` / `count_inviters` / `summary` | メンバーの最新記録・新しい順の記録・招待者ランキング（在籍が多い順、招待コードを特定できた分だけ）・招待者数・ギルド全体の集計 | → `InviteUse \| None` / `list` / `InviterStats` / `int` / `TrackerSummary` |
| `reset_history(db, guild_id, *, expected_revision)` | 参加履歴（`invite_uses`）を削除（キャッシュと設定は残す）。`expected_revision` があれば設定の世代を照合 | → `int`（削除件数） |

- 公開定数: `DEFAULT_FAKE_DAYS=1` / `MIN_FAKE_DAYS=1` / `MAX_FAKE_DAYS=30` / `DEFAULT_NEW_ACCOUNT_DAYS=7` / `MIN_NEW_ACCOUNT_DAYS=0` / `MAX_NEW_ACCOUNT_DAYS=90` / `RESOLUTIONS` / `STATES` / `DETAIL_LABELS`。
- `discord` を import しない。招待一覧の取得・Embed・コマンド・ログ通知は Cog 側で行う。

## services/heat.py — Heat 計算

- **機能概要**: 検知シグナルの重み付け、時間減衰、合計 Heat から段階（`delete`〜`ban`）を決定する。プリセット倍率とギルド単位の上書きに対応。しきい値の昇順検証と、初回 BAN の抑止も行う。
- **利用元**: `cogs/antiraid/` / Web。
- **扱うテーブル**: `heat_state`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `weights_for(overrides=None)` | 配点表（上書き対応） |
| `decay_per_minute(overrides=None)` | 1 分あたりの減衰量 |
| `thresholds_for(preset, overrides=None)` | プリセット別の段階しきい値 |
| `decay_heat(heat, elapsed_seconds, per_minute)` | 減衰計算（0 未満にしない） |
| `stage_for_heat(heat, preset, overrides=None)` | 合計 Heat → `Stage` |
| `await get_heat(db, guild_id, user_id, ...)` | 現在の Heat（減衰込み） |
| `await register_violation(db, guild_id, user_id, weight, ...)` | 加算・減衰・保存し、`(合計, Stage)` を返す（同一ユーザーの加算は直列化） |
| `await reset_heat(db, guild_id, user_id)` | Heat を削除 |
| `validate_thresholds(values)` / `sanitize_overrides(overrides)` | しきい値の順序・上限（`MAX_THRESHOLD`）を検証し、保存済みの上限超過・不正値を無視（配点・減衰量の上限も共有） |
| `cap_stage(stage, *, quarantine_available)` | 隔離ロールが無いサーバーでは実行段階をタイムアウトまでに制限 |
| `effective_stage(stage, prior_stages)` | 初回違反で BAN まで飛ばないよう実効段階を丸める。BAN の前提が無ければ DELETE で止めず、未実行の手前の段階（警告 → タイムアウト → 隔離 → Kick）へ進める |

## services/ai_moderation.py — Jev AI 判定

- **機能概要**: Jev AI（TypeSafe System One）の判定、応答の厳格検証、本文のマスク・圧縮、予算（仮予約→実精算）、レート制限・サーキットブレーカー・短期キャッシュ、任意のデバッグ出力。
- **本文の圧縮（`normalize_text()`）**: ID・メール・電話・URL を伏せて `max_chars`（既定 600）に収める。長文は先頭＋末尾を残し、メール・URL の途中では切らない（境界へずらすのは 96 文字（`_TOKEN_SNAP_MAX`）まで。区切りの無い長い本文では本文が消えないよう途中で切り、そのとき**途中から始まる末尾の URL・メール断片は捨てる**）。
- **利用元**: `cogs/antiraid/`（`on_message`）/ `cogs/admin/`（`/ai`）/ `web/`。
- **扱うテーブル**: `ai_usage_cycles` / `ai_reservations` / `ai_detections`（本文は保存しない）。

### デバッグ出力（既定 OFF）

| 環境変数 | 既定 | 内容 |
| --- | --- | --- |
| `JEV_DEBUG_LOG` | `false` | 判定のたびに 1 行（`status` / `score` / `category` / `confidence` / `chars` / `model` / `band` / `reason`）。本文は出さない |
| `JEV_DEBUG_LOG_CONTENT` | `false` | `JEV_DEBUG_LOG` と両方 `true` のときだけ、マスク済み本文を `text="…"` として付ける |

- 出し先は `logger`（標準出力）だけ。Discord のチャンネル・Web 画面・`ai_detections` には出さない。
- 本文とメタ項目は制御文字（`\r`/`\n`/`\t`・ANSI エスケープの ESC 等）を空白に置換して 1 行にし、1 項目 **240 文字**（`DEBUG_LOG_TEXT_MAX_CHARS`）で切る（`sanitize_log_value()`）。ログ行を偽装されないため。
- 本文は `normalize_text()` のマスク済み（`@user` / `[email]` / `[phone]` 等）のもの。ギルドの opt-in は本文の保存への同意ではないため、既定は点数だけにしてある。

## services/antispam.py — スパムシグナル

- **機能概要**: 1 メッセージから招待リンク・通常リンク・`@everyone`・大量メンション・絵文字過多を抽出し、履歴から連投・類似文を判定する純粋関数群。末尾に付いたランダム文字列（ソルト）を除いた「核」で類似を見るため、`本文 + a8F3kL9z` のような類似文の貫通も検知できる。チャンネル直近の投稿から複数人の分散スパム（クロスユーザー連投）も判定する。
- **利用元**: `cogs/antiraid/` / Web。
- **扱うテーブル**: なし。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `detect_signals(content, *, mention_count, everyone, emoji_count, own_invite_codes)` | 1 メッセージ分の `Signal` 一覧（自サーバーの招待は除外） |
| `count_emojis(content)` | Unicode（ZWJ・肌色・国旗・キーキャップを 1 個と数える）/ カスタム絵文字の数 |
| `extract_invite_codes(content)` / `has_foreign_invite(content, own_codes)` | 招待コードの抽出と他サーバー判定 |
| `extract_links(content, *, own_invite_codes, include_invites)` | 外部リンクの正規化セット（招待は `invite:<コード>`。`http`/`https`・末尾スラッシュは同一視し、ホストだけ小文字化してパス・クエリの大文字小文字は区別する。ホストが無い・ポートが不正・壊れた URL はキーにしない。`]` は URL の一部として扱い、`[` 〜 `]` で囲んで貼られた URL は直前の `[` で判定して閉じ括弧を落とし、**囲みの内側は URL として扱う（`?q=abc!` の `!` は残し、`[URL。]` の全角の句読点だけは落とす）**。招待はホストとパス（`discord.gg/<code>`・`discord.com/invite/<code>` の 1 コードだけ）で判定し、余分なパスが続くものはスキーム無しでも除外する） |
| `detect_rapid(timestamps, now, *, window, threshold)` | 連投判定 |
| `detect_similar(recent_contents, content)` | 類似文の連投判定（同一ユーザー） |
| `is_similar(a, b, *, ratio)` | 類似度判定（全体が 0.9 未満でも、ソルトを除いた核で判定する） |
| `looks_like_salt(token)` / `strip_salt(content)` / `core_of(content)` | 末尾・先頭のソルトの判定と除去、核の取得 |
| `detect_cross_spam(history, *, author_id, content, now, window, min_users, link_min_users, own_invite_codes, include_invites)` | 別ユーザーが「核の類似」（3 人以上）又は「同じ 1 つのリンク」（招待 3 人以上・通常 URL 4 人以上）でつながったときだけ `CrossSpamCluster`（一致した投稿者だけ）を返す。件数だけでは発火しない。複数のリンクが別々に人数を満たしたときは、1 つのリンクの人数としてまとめず説明文に分けて出す |
| `is_similar_cross_user(a, b)` | 別ユーザー同士の「同じ文面のばらまき」判定。短い同一文（`草`・`おはよう`）は対象外 |
| `total_weight(signals, weights=None)` | 合計配点 |
| `combine_rule(signals)` | ルール名（`invite+emoji` など） |

### 判定の考え方

- **短文は緩めない**: 本文全体の類似が 0.9 未満のときだけ核で比べる。核が 10 文字未満のものは核比較を行わない（`おはよう 1` と `おはよう 2` を誤検知しないため）。例外は「両方の投稿からソルトを除けた」場合で、核が 4 文字以上なら同じ文の使い回しとみなす。
- **ソルトの条件**: 6〜40 文字の ASCII 英数字・`-`・`_` で、英字を 1 文字以上含み、数字 2 つ以上（又は数字＋大文字小文字の混在／記号）のもの。`1` や `!!`、`server` のような自然な語はソルト扱いしない。
- **リンクは別枠**: クロスユーザー判定の本文類似はリンク部分を除いて比べ、リンクの共有は別に数える（同じサーバー招待を別々の文で貼るのは誤検知しない）。URL はリンクごとに人数を数え、別々のリンクを足し合わせない。
- **ソルトが無い組は緩めない**: 核比較（0.8・包含率 0.9）は、どちらかから実際にソルトを除去できたときだけ使う。前の文を引用して続きを書いただけの投稿を類似扱いにしないため。本文全体が 0.9 以上似ている組（1 文字違いの宣伝文など）はソルトが無くても類似とみなす。
- **長文の上限**: 正規化後 600 文字を超える本文はファジー比較をせず、完全一致だけを類似とみなす（`SequenceMatcher` でイベントループを止めないため）。同一ユーザー・別ユーザーのどちらの判定にも適用する。上限は**ソルトを除いた核**の長さで見る（長いソルトが付いても核が短ければ比較する。`test_long_limit_is_applied_to_the_core` で固定）。同一ユーザーの既定経路（`is_similar`）も、全文が上限を超えただけなら核で比較を続ける。
- **リンクの表示名は本文に含めない**: `[表示名](URL)` は表示名ごと本文類似の対象から外す（表示名だけが同じで URL が別々の投稿を「同じ文面」と見なさない）。リンクの共有はリンクごとに別途数える。
- **別ユーザーは短文を対象外**: 3 人が同じ「草」「おはよう」と返すのは会話なので、クロスユーザー判定では核 10 文字未満の同一文を数えない（両方にソルトがある場合だけ 4 文字以上で同一文とみなす）。同一ユーザーの連投（`is_similar`）は従来どおり同一文も検知する。

## services/slowmode.py — 一時スローモード

- **機能概要**: 分散スパムを検知したチャンネルのスローモードを一時的に強め、元の秒数を保存して一定時間後に戻すための記録。発動中・クールダウン中は `begin()` が `None` を返し、二重発動しない。
- **利用元**: `cogs/antiraid/`（`on_message` の検知時と、30 秒ごとの復元タスク）。
- **扱うテーブル**: `channel_guards`。
- **Discord 非依存**: `channel.edit()` は Cog 側で行う。ここは「いつ・何秒に戻すか」だけを扱う。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `begin(db, *, guild_id, channel_id, original_delay, applied_delay, hold_seconds, cooldown_seconds, now)` | 一時スローモードを開始（実行中・クールダウン中は `None`）。コミット後に再 SELECT せず、書き込んだ値から `ChannelGuard` を組み立てて返す |
| `due(db, *, now)` | 復元予定時刻を過ぎた発動中のガード一覧 |
| `finish(db, channel_id)` | 復元済みとして閉じる（クールダウンは維持） |
| `get(db, channel_id)` / `active_guards(db, guild_id)` | 1 件取得 / ギルドの発動中一覧（`active_guards` は `db.read()` でコミット済みの行だけを見る） |
| `should_trigger(last_trigger_at, now, cooldown_seconds)` / `restore_delay(guard)` / `still_ours(guard, current_delay)` | クールダウン判定 / 復元する秒数 / 現在値がガードの設定したままか（純粋関数） |

## services/raid.py — アンチレイド

- **機能概要**: 時間窓の参加数からレイドを判定し、JoinGate の条件（新規アカウント・アイコン未設定・不審名）を判定する純粋関数。
- **利用元**: `cogs/antiraid/` / Web。
- **扱うテーブル**: なし。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `is_raid(join_timestamps, now, *, window, threshold)` | 参加急増の判定 |
| `join_gate_reasons(account_age_days, has_avatar, username, ...)` | 引っかかった理由の一覧 |
| `should_quarantine(reasons)` | 隔離すべきか |

## services/antinuke.py — Anti-Nuke

- **機能概要**: 監査ログの操作種別を危険操作として分類し、時間窓の回数が閾値を超えたかを判定する純粋関数。従来トリガー（チャンネル/ロールの作成・削除、BAN/Kick、`administrator` 付与）と、追加トリガー（Webhook 作成・削除、メンバー Prune、危険なロール権限の付与、招待削除、サーバー設定変更）を分けて扱う。追加トリガーは**既定で検知＋通知のみ**（自動処罰はギルド単位の明示 opt-in）で、正規の管理者は `bot_guard.is_trusted_actor()` と同じ基準で除外する。
- **利用元**: `cogs/antiraid/` / Web。
- **扱うテーブル**: なし。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `is_dangerous(action)` | 危険操作か（従来トリガーと追加トリガーの両方） |
| `is_extra_trigger(action)` | 追加トリガー（既定は検知＋通知のみ）か |
| `threshold_for(action)` / `is_over_threshold(action, count_in_window)` | 操作ごとの閾値（追加トリガーは `EXTRA_THRESHOLDS`）と閾値超過か |
| `recent_count(timestamps, now, window)` / `should_trigger(action, timestamps, now, window)` | 時間窓の回数と発動判定 |
| `is_admin_grant(before_administrator, after_administrator)` | 管理者権限の新規付与か |
| `role_update_adds_dangerous_permissions(before, after)` / `role_update_adds_dangerous_permission(before, after)` | ロール更新で追加された危険権限の全件（リスト）/ 最初の 1 件 |
| `role_update_adds_administrator(before, after)` | ロール更新で `administrator` が新たに付与されたか（Anti-Nuke の「管理者付与」検知はこれだけを従来トリガーの処罰対象にする） |
| `is_trusted_actor(*, actor_id, guild_owner_id, has_administrator, role_ids, admin_role_ids, exempt_role_ids)` | 追加トリガーで「正規の管理者」（オーナー・`administrator`・管理者/Mod ロール・除外ロール）として検知から除外するか。`manage_guild` だけでは信頼に数えない（該当操作の実行に必要な権限で、信頼に数えると検知が動かないため） — 純粋関数 |
| `can_punish_extra_actor(*, actor_id, guild_owner_id, has_administrator, has_manage_guild, role_ids, admin_role_ids, exempt_role_ids)` | 追加トリガーの自動処罰（opt-in）の対象にしてよいか。オーナー・`administrator` / `manage_guild`・管理者/Mod ロール・除外ロール・実行者不明は `False`（処罰しない） — 純粋関数 |
| `changed_guild_fields(before, after)` / `describe_action(action)` | `guild_update` で検知対象のサーバー設定（名前・アイコン・バナー・スプラッシュ・バニティ URL）の変更点と、操作の日本語名 |
| `is_safe_role(permissions)` / `action_result(role_stripped, timed_out)` | 剥奪後に残すロールの判定と、実際の処置結果（成功・部分成功・失敗） |
| `describe_action_result(result)` | 通知・履歴用の日本語説明（`dry_run` / `alert_only`（検知のみ） / `role_strip` / `role_strip_partial` / `failed`） |

## services/moderation.py — 処罰履歴

- **機能概要**: 警告・処罰履歴の記録と照会、タイムアウト上限（28 日）のクランプ、有効期限の生成。
- **利用元**: `cogs/admin/` / `cogs/antiraid/` / Web。
- **扱うテーブル**: `punishments`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await record(db, ...)` | 履歴を 1 件記録し ID を返す |
| `await history_for_user(db, guild_id, user_id, *, limit)` | ユーザー単位の履歴（新しい順） |
| `await recent(db, guild_id, *, limit, query=None, since=None, offset=0)` | ギルド全体の履歴（キーワード・期間・ページング） |
| `await count(db, guild_id, *, query=None, since=None)` | 絞り込み条件に合う総件数（ページングの表示用） |
| `await enforced_actions(db, guild_id, user_id, *, limit)` | 過去に実行した処置の種類（初回 BAN の抑止に使用） |
| `clamp_timeout_seconds(seconds)` / `clamp_timeout_minutes(minutes)` | 28 日上限にクランプ |
| `expiry_after(seconds, *, now)` | 有効期限の ISO 文字列 |

## services/warn_escalation.py — 警告の累積オート処置（Warn Escalation）

- **機能概要**: サーバーごとの「警告 N 回でタイムアウト / キック / BAN」ルールの管理と、警告の記録後に発動する 1 ルールの選択・確保・記録。
- **利用元**: `cogs/admin/`（`/warn` のあと、`/warnrule`）、Web（機能設定の警告ルール画面）。
- **扱うテーブル**: `warn_rules` / `warn_rule_firings`。
- **発動の考え方**: 警告 1 件につき最大 1 ルール。条件（しきい値・対象期間）を満たす**未発動**のルールから、いちばん高いしきい値（同点は重い処置）を選ぶ。同じルールは同じユーザーに 1 回だけ（`claim()` の一意索引）。`failed` の行は索引の対象外なので、次の警告でもう一度だけ試す。実際の処置（Discord API）は Cog 側。
- **結果の状態**: `applied`（実行済み）/ `skipped`（見送り・恒久）/ `failed`（処置が Discord に飛んでいないことが確実な失敗。次の警告で 1 回だけやり直す）/ `uncertain`（結果不明。処置 API を呼んだあとの応答喪失・例外・キャンセルや `claimed` の 15 分超過。**自動ではやり直さない**ので、スタッフが Discord 側で実際に処置されたか確認し、必要なら手で対応する）。**`uncertain` を UI（コマンド・Web）から別のステータスへ書き換える機能は持たない**（履歴を書き換えると二重処置の判断材料が失われるため）。`uncertain` のまま履歴に残し、運用者が Discord 側の処置状態（タイムアウト・退出・BAN）と `/history` の処罰履歴を確認して手動で対応する（確認しても自動では何も変えない）。
- **確保の取り消し**: Discord に何も要求せずに中止した回（処置の直前にドライランへ切り替わった・ルールが OFF/変更/削除された）は `abandon()` で `claimed` 行を消す。記録も試行枠も残さないので、次の警告で同じ段階をやり直せる。
- **処置開始の確定点**: `recheck()` の成功が「その 1 件の処置開始」の確定点。その直後に Web 等で `dry_run=True` へ切り替わっても開始済みの 1 件は実行され得るが、次の `/warn` からは新しい設定が適用される（このモジュールは Discord API を呼ばず、`recheck()` も読み取りだけなのでロックを保持しない）。
- **保護設定の読み直し**: `recheck()` はドライラン・ルールと同じ読み取りで**管理者/Mod ロール・除外ロール**も返すので、呼び出し側（Cog）は取得済みのメンバーをその設定と突き合わせ直せる（設定を読んでから処置するまでの間に Web で除外ロールが追加された場合も見送る）。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await list_rules(db, guild_id)` / `await get_rule(db, guild_id, rule_id)` | しきい値の低い順の一覧 / 1 件の取得（`db.read()`） |
| `await create_rule(db, *, guild_id, threshold, window_days, action, duration_seconds, reason, enabled, created_by)` | ルールの追加（既定 OFF・しきい値はギルド内で一意・最大 20 件） |
| `await update_rule(db, guild_id, rule_id, ..., expected_revision=)` | 指定した項目だけ変更（変更点を返す。世代が違えば `WarnRuleError`） |
| `await delete_rule(db, guild_id, rule_id)` | 削除（発動の記録は残す） |
| `await count_warnings(db, guild_id, user_id, *, window_days)` | 対象期間内の警告回数（0 は全期間） |
| `await plan(db, guild_id, user_id)` | 次に発動するルール（`Escalation(rule, warn_count)`）を選ぶ |
| `await claim(db, escalation, user_id=)` / `await finish(db, firing_id, status=, reason=, rule_id=)` / `await abandon(db, firing_id)` | 発動の確保（同一トランザクションでルールと対象期間内の警告数を読み直し、食い違えば確保しない。二重処置を防ぐ）/ 結果の記録（`applied` は**発動行の**ルールの発動回数も加算。`rule_id` を明示して発動行と食い違えば `WarnRuleError` で拒否し、どちらも更新しない）/ 処置せずに中止した確保の取り消し（`claimed` の行だけを消す） |
| `await recent_firings(...)` / `await firings_for_user(...)` | 発動履歴（画面・一覧用） |
| `await attempts_used(db, guild_id, rule_id, user_id)` | その段階を試した回数（`failed` を含む行数）。「次の警告でやり直せる」と言ってよいかの判定に使う（`MAX_ATTEMPTS` に達したら選ばない） |
| `await recheck(db, guild_id, rule)` | 処置の直前の最終確認（ドライラン・ルール・管理者/除外ロールを同じ読み取りで確かめ、`(中止の種類, 理由, 設定)` を返す。中止の種類は `"dry_run"` / `"rule"` / `None`）。成功したらその 1 件の処置開始を確定し、以後の設定変更は次の `/warn` から適用する（読み取りのみでロックを保持しない） |
| `parse_duration(value, unit)` / `parse_duration_text(text)` / `parse_window_text(text)` | `10分`・`1時間30分`・`7日`・`全期間` の解釈 |

## services/punishment_notice.py — 処罰 DM の文面

- **機能概要**: 荒らし対策で処罰したことを対象メンバーへ伝える DM のタイトルと本文を組み立てる純粋関数。サーバー名・処置内容（タイムアウト / 隔離 / キック / BAN）・検知項目・理由・「誤検知ならスタッフへ連絡してください」を 1 通にまとめる。改行と連続空白はつぶし、マークダウン文字はエスケープし、長さを制限する。DM の送信と `discord.Forbidden` の握りつぶしは `cogs/antiraid/` の責務。
- **利用元**: `cogs/antiraid/`。
- **扱うテーブル**: なし。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `build_notice(*, guild_name, action, rule=None, detail=None, duration_text=None)` | DM の `PunishmentNotice(title, description)` を作る（`action` は `moderation.ACTION_*`） |

## services/detections.py — 検知ログ
- **機能概要**: 荒らし検知ログの記録・取得・誤検知解除。`mark_released` は未解除のものだけを更新し、2 回目以降は `False` を返す。
- **利用元**: `cogs/antiraid/` / Web。
- **扱うテーブル**: `detections`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await record(db, ...)` | 検知を 1 件記録し ID を返す |
| `await get(db, detection_id)` | 検知を取得 |
| `await mark_released(db, detection_id, released_by)` | 一度きりの解除（成功したら `True`） |
| `await release_and_reset_heat(db, detection_id, *, guild_id, user_id, released_by)` | 解除と Heat のリセットを 1 トランザクションで行う（Web と Bot の解除で共用） |
| `await recent(db, guild_id, *, limit, query=None, since=None, offset=0)` | 最近の検知（キーワード・期間・ページング） |
| `await count(db, guild_id, *, query=None, since=None)` | 絞り込み条件に合う検知の総件数 |

## services/setup_sessions.py — ウィザード進行状態

- **機能概要**: `/setup` の進行状態（現在ステップ・JSON ドラフト）を `message.id` キーで保存する。
- **利用元**: `cogs/setup/`。
- **扱うテーブル**: `setup_sessions`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await create(db, *, message_id, guild_id, step, draft)` | セッション作成 |
| `await get(db, message_id)` | セッション取得 |
| `await update(db, message_id, *, step, draft)` | ステップ更新・ドラフトのマージ（`message.id` 単位で直列化） |
| `await delete(db, message_id)` | セッション削除 |
| `await cleanup_old(db, *, hours, now)` | 古いセッションの削除（削除件数を返す） |

## services/setup_catalog.py — `/setup` の機能カタログ（司令塔 第 1 弾）

- **機能概要**: 既存の 16 機能を 1 つのカタログに並べ、「必須 / 任意」「現在の状態」「必要権限」「始め方」を返す。**完了の定義** として、未設定（まだ一度も設定していない）と意図的OFF（設定したうえで OFF）を別の状態として数える。
- **利用元**: `cogs/setup/`（機能チェックリスト・ダッシュボードの集計）。
- **扱うテーブル**: なし（設定の読み取りは呼び出し側が行い、`dict` で受け取る）。

### 状態（`FeatureStatus`）

| 値 | 表示 | 意味 |
| --- | --- | --- |
| `complete` | ✅ 完了 | 必須の設定が揃っている（ON で動く） |
| `unset` | ⬜ 未設定 | まだ一度も設定していない（既定 OFF を含む） |
| `off` | ⏸️ 意図的OFF | 設定したうえで OFF にしている（設定行の `updated_at` など、その機能自身の証拠がある） |
| `missing_permission` | 🔒 権限不足 | Bot に必要な Discord 権限が無い（付ければ直る） |
| `manual` | 📝 要手動対応 | Bot からは直せない（公開になったログ CH・削除されたロール・Bot より上のロール・前回保存できなかった項目） |

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `build_snapshot(*, guild_id, settings, features, roles, channels, bot_permissions, bot_top_role_position, assets, blocked)` | カタログ・プリフライトに渡すスナップショットの形を 1 か所に固定する（ID は文字列でも整数にそろえる） |
| `build_checklist(snapshot)` | 機能ごとの状態と集計（`Checklist`）を返す。プリフライトの指摘と、`setup_blocked` の理由を機能へ結び付ける。読み取りのみ |
| `tracked_permissions()` | カタログの全機能が要求する権限（プリフライトで不足を調べる対象） |
| `blocking_permissions(spec, *, role_ids)` | その機能で**いま塞がっている**権限（`manage_roles` は実際にロールを配る設定のときだけ必須） |
| `DRAFT_ITEM_FEATURES` | 下書きの項目 → 機能キーの対応（保存できなかった理由をどの機能に出すか） |

## services/setup_preflight.py — `/setup` の一括プリフライト

- **機能概要**: ギルドのライブ状態（辞書）から、Bot の権限・ロール階層・ログチャンネルの非公開性・`/setup` が作成したものの有無をまとめて診断する。**読み取りのみ**（何度実行しても同じ）。
- **利用元**: `cogs/setup/`（「🩺 一括プリフライトを実行」）・`services/setup_catalog.py`。
- **扱うテーブル**: なし。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `run(snapshot, *, permissions)` | `PreflightResult`（検査結果・足りない権限・チャンネル/ロールごとの理由・注意）を返す |
| `permission_label(name)` | 権限名の日本語表示 |
| `CORE_BOT_PERMISSIONS` | 荒らし対策の土台に必ず要る権限（これが欠けると「要対応」） |

### 判定の考え方

- 権限は `administrator` を持つ場合に全権限として扱う。必須（`CORE_BOT_PERMISSIONS`）が欠ければ「要対応」、機能を ON にしたときだけ要る権限（`manage_roles` など）なら「注意」。
- ログチャンネルは `@everyone` から見えないこと・Bot が投稿できることを確認し、**確認できない場合も拒否**（fail-closed）。
- ロールは Bot が付与するもの（隔離・認証・報酬・自動付与）だけを階層検査し、管理者/除外ロールが Bot より上にあることは「注意」（Discord の仕様でそのロールのメンバーは処罰できない旨を伝える）。

## services/setup_state.py — `/setup` の作成物と保存できなかった理由

- **機能概要**: `/setup` が作ったロール・チャンネルを**名前ではなく ID** で記録し、部分適用で保存できなかった項目と理由を残す。
- **利用元**: `cogs/setup/`（作成時の記録・保存後の理由の記録・ダッシュボードの表示）・`services/setup_catalog.py`（理由の表示）。
- **扱うテーブル**: `setup_assets` / `setup_blocked`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await record_asset(db, guild_id, *, kind, asset_id, name, created_by)` | 作成したロール・チャンネルを ID で記録（同じ ID は名前・作成者を更新） |
| `await list_assets(db, guild_id)` / `assets_payload(assets)` | 記録の一覧と、カタログ・プリフライトへ渡す形 |
| `await forget_asset(db, guild_id, *, kind, asset_id)` | 記録を消す（設定から外したとき） |
| `await set_blocked(db, guild_id, reasons)` / `list_blocked` / `clear_blocked` | 保存できなかった項目と理由（**毎回すべて置き換え**、古い理由を残さない） |
| `await merge_blocked(db, guild_id, *, attempted, reasons)` | 今回の保存で扱った項目（`attempted`）だけを置き換え、**触っていない項目の理由は残す** |

- `kind` は `log_channel` / `quarantine_role` だけ。ID は正の整数だけを受け付け、名前・理由は上限の長さで切る。

## services/view_state.py — 永続 View の状態

- **機能概要**: 確認 Button・検知ログ・パニックパネルの状態を `message.id` キーで保存する。
- **利用元**: `cogs/admin/` / `cogs/antiraid/`。
- **扱うテーブル**: `view_states`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await save(db, *, message_id, guild_id, kind, payload)` | 保存（upsert） |
| `await get(db, message_id)` | 取得 |
| `status_of(state)` | 状態（`pending` / `executing` / `canceled` / `interrupted`） |
| `await claim(db, message_id, kind, *, status)` | `pending` のときだけ `executing` / `canceled` へ原子的に遷移。`executing` のまま `STALE_EXECUTING_SECONDS` を超えた確認は `interrupted` へ移す |
| `await release_claim(db, message_id)` | 実行失敗時に `pending` へ戻す（`executing` のときだけ。`interrupted` は戻さない） |
| `await update_payload(db, message_id, *, kind, fields, require_status)` | 種別・状態を確認し、payload の一部だけを原子的に更新（理由の変更など。`save()` の全体上書きで状態を巻き戻さない） |
| `await recover_interrupted(db, *, max_age_seconds)` | 起動時に実行中のまま残った確認を `interrupted`（結果不明）へ移す（既定は経過時間に関係なく全て。このプロセスで実行中の `db.active_claims` は対象外） |
| `mark_active(db, message_id)` / `unmark_active(db, message_id)` | このプロセスで実行中の確認を記録する（プロセス停止で残った `executing` と区別する） |
| `await delete(db, message_id)` | 削除 |
| `await latest_by_kind(db, guild_id, kind)` | 指定種別の最新状態（`/panic off` で使用） |

## services/backup.py — 構成バックアップ

- **機能概要**: サーバー構成スナップショット（チャンネル・ロール・権限の JSON）の保存・取得・削除、最大 3 枠のローテーション、定期自動保存の設定と期限判定、payload のハッシュ（SHA-256）・サイズ上限（2MB）、復元プレビュー（ドライラン差分）と**復元プラン**の純粋計算、復元で作った項目の対応（リンク）の保存を扱う。Discord オブジェクトからペイロードを組み立てるのは Cog 側の責務で、実際の Discord API 呼び出し（復元の実行）も Cog 側。
- **利用元**: `cogs/backup/` / `cogs/setup/` / Web（予定）。
- **扱うテーブル**: `backups` / `backup_config` / `backup_restore_links`。
- **定数**: `MAX_SLOTS=3`・`MIN_INTERVAL_HOURS=6`・`MAX_INTERVAL_HOURS=720`・`DEFAULT_INTERVAL_HOURS=24`・`MAX_PAYLOAD_BYTES=2MB`・`OUT_OF_SCOPE_TEXT`（対象外の文言の唯一の出どころ）・`SKIP_REASON_LABELS`（見送り理由の日本語。Embed とテストで共有）・`PREVIEW_NOTES`（安全モードの前提）・`PREVIEW_STRIP_NOTICE`・`PREVIEW_LEGACY_NOTICE`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `validate_kind(value)` / `validate_interval(value)` | 種別・間隔（時間）の検証。範囲外は `ValueError` |
| `canonical_json(payload)` / `payload_hash(payload)` / `payload_size(payload)` | キー順に依存しない JSON・SHA-256・UTF-8 バイト数 |
| `await create_snapshot(db, *, guild_id, payload, kind='manual', created_by=None)` | 手動（または明示的な自動）保存。3 枠が埋まっていれば `BackupLimitReached`、2MB 超は `PayloadTooLarge`。自動は古い自動だけを消す |
| `await create_auto_snapshot(db, *, guild_id, payload, now=None)` | 定期自動保存の 1 回分。`AutoSaveResult`（`created` / `unchanged` / `blocked` / `disabled` / `too_large`）。設定・重複判定・古い自動の削除・保存を 1 トランザクションで行う |
| `await latest(db, guild_id, *, kind=None)` / `await get_snapshot(db, guild_id, backup_id)` | 最新／指定 ID のスナップショット |
| `await list_snapshots(db, guild_id, *, limit=3, offset=0)` | 新しい順の一覧（ページ送り用に `offset`） |
| `await delete_snapshot(db, guild_id, backup_id)` | 指定 ID を削除して内容を返す（他ギルドは消さない） |
| `await count_snapshots(db, guild_id)` / `await slot_counts(db, guild_id)` | 件数／`(手動, 自動)` の件数 |
| `await get_config(db, guild_id)` | 自動保存の設定（未保存なら既定 OFF・24 時間。書き込まない） |
| `await save_config(db, guild_id, *, auto_enabled=None, interval_hours=None, updated_by=None)` | 設定を保存し `(最新の設定, 変更点)` を返す（変更なしなら書き込まない） |
| `describe_change(key, values)` | 設定変更の日本語表記（監査記録用） |
| `await due_guilds(db, *, now=None)` | 自動保存の期限が来たギルド ID（前回の保存・見送りの新しい方から間隔を過ぎたもの） |
| `await record_audit(db, guild_id, event_type, *, actor_id, actor_name, detail)` | 詳細監査ログが ON のギルドだけ 1 件記録し、記録した設定を返す（OFF は `None`）。Cog の外に置き、Cog 再読み込みで参照が古くならないようにする |
| `await record_created(db, guild_id, backup, *, actor_id, actor_name)` | 手動バックアップ作成の監査記録（`/backup create` と `/setup` ダッシュボードで共通） |
| `build_preview(backup_payload, current_payload, *, guild_id=None, bot_top_position=None, actor_top_position=None, default_role_id=None, schema_version=None, hidden_channel_ids=frozenset(), links=None)` | **復元プレビュー（ドライラン差分）の純粋関数**。同期・`discord` 非依存・I/O なし。作成／更新（何が変わるかの要約）／変更なし／スキップ（理由つき）／危険権限の剥離（新しく付く分だけ）を `BackupPreview` で返す。旧形式 v1 は保存されていない項目を比較しない |
| `ensure_same_guild(payload, guild_id)` | payload の `guild.id` が別ギルドなら `PreviewGuildMismatch`（同一ギルド限定）。`id` が読めない・範囲外なら fail-closed。`get_snapshot()` / `delete_snapshot()` も範囲外の ID は `None` にする（SQLite の `OverflowError` を出さない） |
| `permission_names_for_bits(bits)` / `DISPLAY_PERMISSION_BITS` | 権限ビットを表示用の権限名に直す（危険権限は `services/role_validation.PERMISSION_BITS` が唯一の出どころ） |
| `PreviewItem` / `PreviewChange` / `PreviewSkip` / `StrippedPermission` / `BackupPreview` | 差分の結果。`BackupPreview.creates_of(kind)`・`unchanged_of(kind)`・`stripped_count`・`skip_counts()` を Embed 側が使う。`BackupPreview.plan` に復元の実行計画（`RestorePlan`）が入る |
| `plan_digest(plan, current_payload=None)` | 復元プラン（と、その計算に使った今の構成）の SHA-256。`/backup restore` が「確認した差分」と「実行する内容」を比べる（構成が変わっていたら実行しない） |
| `RestorePlan` / `RestoreRole` / `RestoreChannel` / `RestoreOverwrite` | 復元プラン。`build_preview()` がプレビューと同じ計算から作り、Cog の `apply_restore_plan()` がそのまま実行する。`current_id` が `None` なら作成、値が `None` の項目は「変更しない」。`links` を渡すとバックアップ上の ID を実際の ID に読み替える（冪等な再実行） |
| `await get_restore_links(db, guild_id, backup_id)` | 復元で作った項目の対応 `{("role"|"channel", バックアップ上の ID): 実際の ID}` |
| `await add_restore_link(db, guild_id, backup_id, *, kind, backup_target_id, live_id)` | 1 件の対応を保存（同じキーは上書き）。作成直後に 1 件ずつ呼び、途中で止まっても作り直さない。バックアップが既に消えているときは保存せず `BackupError`（呼び出し側が作成を取り消す） |
| `await clear_restore_links(db, guild_id, backup_id)` | 対応をすべて消して件数を返す（`delete_snapshot()` も同じトランザクションで消す） |
| `PREVIEW_KIND_ROLE` / `PREVIEW_KIND_CATEGORY` / `PREVIEW_KIND_CHANNEL`・`SKIP_*` | 種別とスキップ理由の定数（文言は `SKIP_REASON_LABELS`） |

## services/duration.py — 期間解析

- **機能概要**: `10m` / `2h` / `1d` / `1h30m` 形式の期間文字列を秒数へ変換し、日本語表記へ整形する純粋関数。
- **利用元**: `cogs/reminders.py` / `cogs/giveaway.py` / Web。
- **扱うテーブル**: なし。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `parse_duration(text, *, minimum, maximum)` | 期間文字列 → 秒数。不正・下限未満・上限超過は `ValueError` |
| `format_duration(seconds)` | 秒数 → `1日2時間` などの日本語表記 |
| `Duration(seconds).text` | 秒数を保持して表記を返す |

## services/rolepanel.py — ロールパネル

- **機能概要**: ロールパネルの設定（タイトル・説明・`single`/`multi`・対象ロール ID・専用ID）を `message.id` キーで保存する。ロールの付け外しは Discord API 側の責務。
- **利用元**: `cogs/rolepanel/` / Web。
- **扱うテーブル**: `rolepanel_panels`（`short_id` はギルド内で一意・`UNIQUE (guild_id, short_id)`、スキーマ v20）。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await create_panel(db, ...)` | パネルを保存（upsert）。専用IDを同一トランザクションで採番（`MAX+1`、upsert 時は既存 ID を維持）。モード・ロール数を検証し、管理者/除外/隔離ロールとの重なりは `ValueError` |
| `await get_panel(db, message_id)` | パネル取得（メッセージ ID） |
| `await get_panel_by_short_id(db, guild_id, short_id)` | 専用IDで取得（`(guild_id, short_id)` の複合条件。別ギルドは不可） |
| `await resolve_panel(db, guild_id, value)` | `panel_id` 引数の解決。専用ID（6 桁まで）を優先し、17 桁以上はメッセージ ID としても照合。数字以外・桁外れは `ValueError` |
| `parse_panel_ref(value)` | `panel_id` 引数の検証（数字のみ・SQLite INTEGER の範囲内） |
| `await list_panels(db, guild_id, *, limit)` | 新しい順の一覧 |
| `await search_panels(db, guild_id, query, *, limit)` | 専用ID・メッセージID・タイトルで検索（一致した結果に件数制限。オートコンプリート用） |
| `await add_roles(db, message_id, role_ids)` | 対象ロールを追加（上限 25 個）。管理者/除外/隔離ロールとの重なりは `ValueError` |
| `await remove_roles(db, message_id, role_ids)` | 対象ロールを削除（最後の 1 個は不可） |
| `await update_panel(db, message_id, *, guild_id, ...)` | タイトル・説明・モード・ロールを編集（渡した項目だけ。専用IDは不変、予約ロールとの重なりは `ValueError`）。ロールを変えない編集は `expect_role_ids` で同時変更を検出。`audit` を渡すと**同じトランザクションで監査ログに記録**する（Web からの変更） |
| `await move_panel(db, message_id, *, guild_id, new_message_id, new_channel_id)` | 再投稿したメッセージへ付け替え（専用IDはそのまま） |
| `await restore_panel_location(db, *, guild_id, expected_message_id, message_id, channel_id)` | 再投稿が失敗したとき、登録が `expected_message_id` のままなら元へ戻す（条件付き・`True`/`False`） |
| `iter_panels(db, guild_id, *, batch_size)` | ギルドの全パネルを 1 つのクエリから分割して順に返す（`db.read()` で書き込みと排他し、未確定の行を数えない・非同期ジェネレーター） |
| `await delete_panel(db, message_id, *, guild_id, audit=None)` | パネル削除（`guild_id` を渡すとそのギルドのパネルだけ）。`audit` を渡すと削除と同じトランザクションで監査ログに記録する |
| `toggle(role_ids, role_id)` | 付け外しの判定（`added` / `removed`） |
| `plan_toggle(member_role_ids, panel_role_ids, selected, *, multiple)` | 選ばれた全ロールから一括の付け外し計画（`TogglePlan`：`add` / `remove` / `ignored`）を作る（複数選択対応・純粋関数） |
| `validate_mode` / `clean_title` / `clean_description` / `normalize_role_ids` | 入力検証 |

## services/verify.py — 認証パネル

- **機能概要**: 認証パネルの設定（認証方式・投稿先・認証済みロール・任意の未認証ロール・文面・ON/OFF・投稿したメッセージ）と、計算問題の出題・照合、Web 認証の短命・1 回限りのトークンと待ち行列を扱う。ロールの付与そのものは Cog 側。
- **利用元**: `cogs/verify.py` / Web（機能設定の「🛡️ 認証（Verify）」・公開の Web 認証ページ `/verify/<token>`）。
- **扱うテーブル**: `verify_settings` / `verify_challenges`（スキーマ v23）・`verify_web_requests`（スキーマ v45）。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await get_settings(db, guild_id)` | 設定取得（未保存は `enabled=False` の既定値。書き込まない・`db.read()`） |
| `await has_settings(db, guild_id)` | 保存済みか（`db.read()`） |
| `await save_settings(db, guild_id, *, mode, verified_role_id, unverified_role_id, channel_id, title, description, enabled, updated_by, expect_updated_at=None, audit=None)` | 設定を保存（`enabled` は必須＝明示 opt-in）。方式・文面・ロール ID を検証し、認証済みと未認証に同じロールを指定したら `ValueError`。`expect_updated_at` を渡すと、読み取ってから保存するまでの同時編集を `ValueError` にする。`audit` を渡すと同じトランザクションで `dashboard_audit_logs` に記録 |
| `await set_enabled(db, guild_id, enabled, *, updated_by, audit=None)` | ON/OFF だけを切り替え（設定が無ければ `None`） |
| `await set_panel_message(db, guild_id, *, message_id, posted_channel_id)` | 投稿したパネルの実際の位置を記録（`None` で登録解除）。設定上の投稿先 `channel_id` とは別に持つ |
| `make_problem(rng=None)` | 足し算・引き算の計算問題を 1 問作る（`(問題文, 正解)`・純粋関数。引き算の答えは負にしない） |
| `normalize_answer(value)` | 答えの正規化（NFKC・空白除去。全角数字も受ける） |
| `await start_challenge(db, guild_id, user_id, *, settings_version, rng=None, now=None)` | 出題を保存し `(出題, 待ち時間の秒数)` を返す。押し直すと問題は変わるが**挑戦回数と期限は引き継ぐ**（上限到達中は `None` と残り秒数を返し、新しい問題を出さない）。期限切れの行も同じトランザクションで掃除 |
| `await get_challenge(db, guild_id, user_id)` | 出題中の問題を取得（`db.read()`） |
| `await submit_answer(db, guild_id, user_id, answer, *, settings_version=None, now=None)` | 答えを照合して `(結果, 出題)` を返す。結果は `ok` / `wrong` / `locked`（3 回で上限。期限までは正解も受け付けない）/ `stale`（出題後に設定が変わった）/ `expired`（10 分）/ `missing`。正解・期限切れ・設定変更で出題を消し、上限では期限まで残す |
| `clear_challenge` / `clear_guild_challenges` | 出題の取り消し（認証成功・停止・削除時） |
| `panel_text(settings)` / `default_description(mode)` / `panel_payload(settings)` | パネルの文面（未設定なら既定）と、Bot/Web で受け渡す dict |
| `validate_mode` / `clean_title` / `clean_description` / `validate_roles` | 入力検証（ロールは正の整数・2 つの同一指定を拒否） |
| `make_web_token(secret, *, guild_id, user_id, settings_version, nonce, expires_epoch)` / `parse_web_token(token, secret, *, now=None)` | Web 認証トークン（`v1.<payload>.<HMAC-SHA256 署名>`）の発行と検証（署名・形式・期限。DB を見ない純粋関数）。秘密が空なら平文に戻さず拒否（fail-closed） |
| `await web_token_secret(db, configured="")` | Web 認証トークンの署名鍵（`services.sessions.resolve_secret` と同じ鍵。Bot と Web で共有） |
| `await issue_web_request(db, guild_id, user_id, settings_version, secret, *, now=None, ttl_seconds=600)` | トークンを発行して待ちリクエストを保存（1 人 1 件・再発行で置き換え）。30 日超の行とギルド 500 件超の古い行を掃除し `(生のトークン, WebVerifyRequest)` を返す |
| `await validate_web_token(db, token, secret, *, now=None)` | 署名・期限と保存行（宛先のユーザー・ギルド・設定の世代）を照合する（消費しない） |
| `await consume_web_token(db, token, secret, *, now=None)` | 条件付き DELETE で 1 回だけ消費（同時に 2 回送られても成功は 1 回）。成功時のみ `WebTokenClaims` を返す |
| `await reserve_web_token(db, token, secret, *, now=None, claim_ttl_seconds=60)` / `await release_web_token(db, token)` / `await finalize_web_token(db, token)` | Web 認証ページの予約（`claimed_at` を条件付きで立てる・同時送信は 1 件だけ・古い予約は 60 秒で取り直せる）・失敗時の解放（同じリンクで再試行）・成功時の確定（トークンの行だけ削除する） |
| `await list_web_requests(db, guild_id, *, limit=50, before=None)` / `await count_web_requests(db, guild_id, *, before=None)` / `await latest_requested_at(db, guild_id)` / `await delete_web_request(db, guild_id, user_id, *, token_hash=None)` / `await clear_web_requests(db, guild_id, *, before=None)` / `request_is_active(request, *, now=None)` | 待ちリクエストの一覧（古い順・最大 200）・件数・最新の発行時刻（確認画面の区切り `cutoff`）・削除（`token_hash` を渡すとそのトークンの行だけ）・却下（`before` までの分だけ）・リンク有効判定 |
| `MODES` / `MODE_LABELS` / `WEB_TOKEN_TTL_SECONDS`（10 分） / `MAX_WEB_REQUESTS_PER_GUILD`（500） | 認証方式 `button` / `math` / `web` と Web 認証の定数 |

- 危険な権限（`administrator` / `manage_guild` / `manage_roles` / `manage_channels` / `kick_members` / `ban_members` / `moderate_members` ほか）・Bot の最上位ロール以上・外部連携（`managed`）・`@everyone`・チャンネル権限の上書きの危険な権限・予約ロール（管理者/Mod・除外・隔離）との重なりは、**保存時（コマンド・Web）と付与時の両方**で `services/role_validation.py` / `cogs/ui.py` が検証する（この層は値の保存と計算問題だけ）。
- **未認証の隔離を前提にした例外**: 認証済みロールに限り、`grant_role_problem(..., allow_private_channels=True)` で「非公開チャンネルの閲覧」の上書きを許可する（危険な権限の上書きは許可しない）。`private_channel_grants()` が対象チャンネル名を返し、Cog・Web の注意表示に使う。
- 認証の成功・部分成功・拒否は `services/logging.py` の詳細監査ログ（`verify_success` / `verify_partial` / `verify_denied`）に残す（Cog 側）。計算問題の不正解・上限・期限切れ・設定変更も `verify_denied` に残す。認証待ちの一括承認・却下は `verify_bulk_approve` / `verify_bulk_reject` に件数だけを残す（個人情報を増やさない）。Web 認証のトークンには IP アドレス・端末情報を含めず、保存するのもユーザー ID・ギルド ID・設定の世代・有効期限・トークンのハッシュだけにする。

## services/tempvoice.py — 自動ボイスチャンネル（Temp Voice）

- **機能概要**: ハブ VC に入った人へ個人専用の VC を作る機能の設定（ハブ VC・作成先カテゴリ・コントロールパネルの投稿先・部屋名テンプレート・既定の人数制限・同時部屋数の上限・空室の自動削除・起動時の孤児掃除・ON/OFF）と、いま生きている部屋の記録を扱う。チャンネルの作成・移動・権限の上書き・パネルの送信は Cog 側。
- **利用元**: `cogs/tempvoice/` / Web（機能設定の「🔊 自動ボイス」）。
- **扱うテーブル**: `tempvoice_settings` / `temp_voice_channels`（スキーマ v24）。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await get_settings(db, guild_id)` / `has_settings` | 設定取得（未保存は `enabled=False` の既定値。書き込まない・`db.read()`） |
| `await save_settings(db, guild_id, *, hub_channel_id, category_id=None, panel_channel_id=None, name_template=None, default_user_limit=0, max_rooms=20, delete_when_empty=True, cleanup_on_startup=True, enabled=False, updated_by=None, expect_updated_at=None, audit=None)` | 設定を保存（ハブ VC は必須。自動で作った部屋はハブにできない）。テンプレート・人数制限（0〜99）・同時部屋数（1〜100）・チャンネル ID を検証し、`expect_updated_at` で同時編集を `ValueError` にする。`audit` を渡すと同じトランザクションで `dashboard_audit_logs` に記録 |
| `await set_enabled(db, guild_id, enabled, *, updated_by=None, audit=None, expected_version=None)` | ON/OFF だけを切り替え（未設定・削除済みの設定は `None`）。`expected_version` を渡すと、その世代（`updated_at`）のままのときだけ切り替える（確かめたあとに保存された新しい設定の ON/OFF を変えない。不一致なら `None`） |
| `await delete_settings(db, guild_id, *, audit=None, expected_version=None)` | 設定を削除（行は消さず `deleted_at` を残し、世代を削除した日時に進める＝削除前に開いた画面からの書き戻しを防ぐ）。`expected_version` を渡すと、その世代（`updated_at`）のままのときだけ消す（世代を確かめてから削除するあいだに保存された設定を消さない。不一致なら設定も監査ログも変えず `False` を返す）。Cog は先に Discord で部屋を消し、**消せた部屋の記録だけ**を消してから設定を消す（消せなかった部屋の記録は残して再試行できるようにする） |
| `await add_room(db, guild_id, channel_id, owner_id, *, hub_channel_id=None, control_channel_id=None, control_message_id=None, name="", user_limit=0)` | 作った部屋を記録。**1 人 1 部屋**（すでに持っていれば `ValueError`。`(guild_id, owner_id)` の一意索引でも守る） |
| `await get_room` / `get_room_by_owner` / `get_room_by_panel` / `list_rooms` / `list_all_rooms` | 部屋の照会（パネルのメッセージ ID → 部屋は、`custom_id` に動的な値を入れないための入口） |
| `await count_rooms` / `count_owned` | ギルド全体・本人の部屋数（上限判定用） |
| `await remove_room(db, channel_id)` | 記録を消す（Discord の削除が成功または NotFound を確認したあとに呼ぶ。二重削除の防止のため、消せた 1 回だけ `True`） |
| `await update_room(db, channel_id, *, name=None, user_limit=None, locked=None, hidden=None, saved_overwrites=None, control_channel_id=None, control_message_id=None)` | 状態の部分更新（`None` の項目は変えない。`saved_overwrites` はロック前の権限の控え） |
| `await claim_owner(db, channel_id, new_owner_id, *, expected_owner_id)` | 部屋主を譲る。譲る前に相手が同じギルドで別の部屋を持っていないか確かめ、条件付き UPDATE で `expected_owner_id` が一致したときだけ成功（同時押しで 1 人だけ勝つ）。相手がすでに別の部屋の部屋主なら `ValueError`（レースに負けた `False` と区別。一意索引は最終防御） |
| `await clear_guild_rooms(db, guild_id)` | ギルドの部屋の記録をすべて消し、消した部屋を返す（設定の削除に使う） |
| `render_room_name` / `sanitize_room_name` / `clean_name_template` | 部屋名の生成と検証。`{user}` / `{username}` を差し込み、改行・制御文字・`@everyone` のメンションを落として 100 文字に切る |
| `creation_problem(*, owned_rooms, guild_rooms, max_rooms, category_channels, has_category, guild_channels=None, per_user_limit=1)` | 作れるかを判定する純粋関数（1 人 1 部屋・ギルド上限・カテゴリ 50 チャンネル・ギルド 500 チャンネル） |
| `owner_after_leave` / `owner_candidates(owner_id, members, *, owner_still_present)` | 部屋主が退出したときの次の部屋主を、部屋に早く入った順に返す純粋関数（時刻が分からない人は後ろ。呼び出し側は別の部屋を持つ人を飛ばす） |
| `validate_user_limit` / `validate_max_rooms` / `clean_channel_id` | 入力検証（`10.5` や `1_0` を別の数として保存しない） |

- 同時入室・二重生成・空室の削除を安全にする仕組みはこの層と Cog の両方に置く。Cog は `(ギルド, ユーザー)` 単位のロックで連続入室を直列化し、DB は一意索引で 1 人 1 部屋を守る。空室の削除は Cog がチャンネル単位のロックで直前に人数を取り直し、**Discord の削除が成功（または NotFound）してから** `remove_room()` で行を消す（消せなかったときは行を残して次の掃除で再試行する）。
- 部屋の作成・削除・譲渡・パネル操作は `services/logging.py` の詳細監査ログ（`tempvoice_create` / `tempvoice_delete` / `tempvoice_transfer` / `tempvoice_update` / `tempvoice_kick` / `tempvoice_denied`）に残す（Cog 側）。

## services/welcome.py — ウェルカム設定

- **機能概要**: ギルドごとの通知チャンネル・入退室メッセージ・自動付与ロール・有効フラグを保存し、プレースホルダーを置換する。
- **利用元**: `cogs/welcome.py` / Web。
- **扱うテーブル**: `welcome_settings`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await get_settings(db, guild_id)` | 設定取得（未保存は既定値） |
| `await toggle_enabled(db, guild_id, *, allow_role_resume=True)` | ON/OFF を保存時点の値から 1 回だけ反転して保存（同時操作でも失わない）。戻り値は **`(updated_settings, was_enabled)`**（commit 後に読み直さず、トランザクション内の値から作る）。`allow_role_resume=False` で OFF→ON になる場合に自動付与ロールが残っていれば `ValueError`（呼び出し側が読んでから反転するまでの間に OFF になっても、ロール付与を再開できない）。`approved_auto_role_ids` を渡すと、その範囲のロールだけを確認済みとして扱い、確認後にロールが追加・差し替えられていたら `ValueError` |
| `await update_settings(db, guild_id, *, audit, expect_auto_role_ids=None, expect_enabled=None, changes=None, **fields)` | 部分更新（未知キー・長すぎる文・範囲外のロール ID は `ValueError`）。`changes` を渡すと、**書き込みトランザクション内で確定した差分** `{キー: (変更前, 変更後)}` を埋める（正規化・同時更新後の値で判定）。`auto_role_ids` が管理者/除外/隔離ロールと重なる場合も `ValueError`。`expect_auto_role_ids` / `expect_enabled` を渡すと、書き込みトランザクション内で読み直した値と一致するときだけ保存する（認可に使った状態が同時操作で変わっていたら `ValueError`。ロール ID は順序を無視して集合で比較） |
| `render(template, *, user, mention, server, count)` | プレースホルダー置換（未知の `{}` は残す） |
| `validate_message` / `normalize_auto_roles` | 入力検証 |

## services/temp_roles.py — 期限付きロール（Temp Role）

- **役割**: 付与したロールに期限を付け、期限が来たら剥がすための記録と判定（純粋関数・DB 操作）。
- **利用元**: `cogs/temp_roles.py` / Web（`web/routes/roles.py`）。
- **扱うテーブル**: `temp_role_settings` / `temp_roles`（スキーマ v40）。
- **既定 OFF**: 設定行が無いギルドは既定値（`enabled=False`・`max_days=365`）を返し、`enabled` が 0 のあいだ `cogs/temp_roles.py` は付与コマンドを受け付けない。ただし付与済みの記録の期限切れ剥離は続ける（期限付きで配ったロールを永続化させない）。
- **期間**: `parse_duration()` は `services/duration.py` を使い、下限 1 分・上限はギルドの `max_days`（1〜365 日）。
- **剥離の失敗**: `record_failure()` が `attempts` を +1 し、指数バックオフ（60 秒 → 最大 1 時間）で `next_attempt_at` を設定する。`MAX_ATTEMPTS = 48`（最大 1 時間間隔で約 45 時間）に達したら `failed` にして残す（`list_failed()`）。`failed` の行は `grant()` で同じ行を有効へ戻し、`expire_now()` で再試行、`mark_revoked(allow_failed=True)` で手動片付けができる。剥離の完了は `mark_revoked(expected_expires_at=...)` で期限が変わっていない行だけを閉じる。
- **掃除**: 終わった記録（`revoked` / `failed`）は 30 日より古いものを Cog のループが 1 時間ごとに消す（`purge_finished()`）。

## services/sticky_roles.py — スティッキーロール（退出→再参加時のロール自動復元）

- **期限付きロールとの関係**: Cog の退出時の保存と復元で、`temp_roles.role_ids_for_user()` を使い、期限付きロール（有効・剥離失敗中）の記録がある役割は保存・復元しない（期限を無視して復元され、自動剥離が効かなくなるのを防ぐ）。
- **機能概要**: ギルドごとの設定（ON/OFF・対象モード・対象/除外ロール・保持日数）と、退出時のロールのスナップショット（保存・取得・消費・期限切れ掃除・件数上限）を扱う。危険な権限・予約ロールなどの安全判定は Cog と `role_validation` が行い、この層は「保存された値から、いまの設定で復元してよい ID を選ぶ」純粋関数 `select_role_ids` を持つ。
- **利用元**: `cogs/sticky_roles.py` / Web（`web/routes/stickyroles.py`）。
- **扱うテーブル**: `sticky_role_settings` / `sticky_role_snapshots`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await get_settings(db, guild_id)` / `await has_settings(db, guild_id)` | 設定取得（未保存は既定値・既定 OFF）/ 行の有無 |
| `await update_settings(db, guild_id, *, audit, expected_revision=None, expect_role_ids=None, expect_enabled=None, changes=None, **fields)` | 部分更新（`enabled` / `mode` / `role_ids` / `excluded_role_ids` / `retention_days`）。`revision`・`expect_role_ids`・`expect_enabled` を書き込みトランザクション内で照合し、`changes` に確定した差分を返す。`audit` を渡すと `dashboard_audit_logs` にも記録する |
| `await save_snapshot(db, guild_id, user_id, role_ids, *, retention_days=30, now=None)` | 退出時のロールを保存（同じ人は上書き・空なら削除）。保存のたびに期限切れと上限超過（`MAX_SNAPSHOTS_PER_GUILD = 2000`）を掃除する |
| `await get_snapshot(...)` / `await take_snapshot(...)` / `await delete_snapshot(...)` | 取得（期限切れは `None`）/ 取得と削除を 1 トランザクションで行う 1 回きりの消費（再参加時の復元）/ 削除 |
| `await purge_expired(db, *, guild_id=None, now=None)` / `await count_snapshots(db, guild_id)` | 期限切れの一括削除（1 時間ごとの定期タスクから）/ 有効な保存件数 |
| `select_role_ids(saved_role_ids, settings, *, eligible_role_ids)` | 保存済みロールから、いまの設定（OFF なら空・除外優先・`selected` は対象ロールだけ）と安全条件（`eligible_role_ids`）で復元してよい ID を保存順で返す |
| `validate_retention_days` / `validate_mode` / `normalize_role_ids` | 入力検証（保持日数 1〜90・モード 2 値・ロール ID 50 個まで） |

## services/ngword.py — NGワードフィルタ（単語・フレーズ・正規表現の照合）

- **機能概要**: ギルドごとの設定（ON/OFF・処置 `delete`/`heat`/`warn`・除外ロール/チャンネル）と、単語・フレーズ・正規表現の登録（検証・上限・重複・削除）を扱う。照合は日本語の崩し書きを正規化した本文に対して行い、コードブロック（閉じられていないものは末尾まで）・カスタム絵文字・メンションは対象から外す（インラインコードは判定する）。
- **利用元**: `cogs/antiraid/filter.py`（`/filter` とメッセージ受信時の判定）/ Web（`web/routes/filter.py`）。
- **扱うテーブル**: `ngword_settings` / `ngword_entries`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await get_settings(db, guild_id)` / `await has_settings(db, guild_id)` | 設定取得（未保存は既定値・既定 OFF）/ 行の有無 |
| `await update_settings(db, guild_id, *, audit, expected_revision=None, changes=None, **fields)` | 部分更新（`enabled` / `action` / `excluded_role_ids` / `excluded_channel_ids`）。`revision` を書き込みトランザクション内で照合し、`changes` に確定した差分を返す。`audit` を渡すと `dashboard_audit_logs` にも記録する |
| `await list_entries(db, guild_id, *, kind=None)` / `await count_entries(db, guild_id)` | 登録一覧（登録順）/ 種類ごとの件数 |
| `await add_words(db, guild_id, raw, *, created_by=None, audit=None)` | 1 行 1 語で一括追加（検証・正規化後の重複・200 語の上限）。追加・重複・拒否（理由つき）を `WordAddResult` で返す |
| `await add_regex(db, guild_id, raw, *, created_by=None, audit=None)` | 正規表現を 1 本追加（構文・長さ 100 文字・ReDoS の危険・20 本の上限・重複を検証） |
| `await remove_entry(db, guild_id, entry_id, *, audit=None)` / `await remove_by_value(db, guild_id, raw, *, audit=None)` | ID 指定で削除（別ギルドの登録は削除しない）/ 単語（崩し書きも正規化）または正規表現の文字列で削除 |
| `normalize_text` / `normalize_word` / `normalize_preview` / `strip_non_content` | 照合用の正規化（単語用の連結形 `compact`・正規表現用の `regex_text`）、プレビュー用、コードブロック等の除去 |
| `match_entries(entries, content)` | 本文に一致する最初の登録を返す（単語・フレーズを先に、次に正規表現） |
| `validate_word` / `validate_regex` / `regex_safety_problem` | 入力検証（単語は正規化後 2 文字以上・100 文字まで。正規表現は後方参照・入れ子の繰り返し・隣り合う繰り返し・1 本あたり 4 個を超える量指定子・50 を超える繰り返し回数を拒否） |
| `parse_word_input` / `normalize_id_list` | 一括入力の分割 / 除外ロール・チャンネル ID の検証（50 件まで） |

## services/ngword_automod.py — NGワードの Discord 純正 AutoMod 同期

- **機能概要**: `ngword_entries` の単語・フレーズのうち Discord AutoMod の KEYWORD ルールに安全に載せられるものだけを、Bot が作成した専用ルール（ルール名 `AUTOMOD_RULE_NAME`・保存 ID）へ同期するための変換・上限のクランプ・スキップ集計と、同期設定（自動同期 ON/OFF）・同期状態の DB 操作。Discord API の呼び出し（権限確認・ルールの有効/無効をフィルタ ON/OFF と全体ドライランに合わせる・除外超過時の失敗）は `cogs/antiraid/automod.py`。
- **利用元**: `cogs/antiraid/automod.py`（`/filter automod sync|toggle|remove`） / `cogs/antiraid/filter.py`（`/filter automod status` と自動同期） / Web（`web/routes/filter.py` の AutoMod カード）。
- **扱うテーブル**: `ngword_automod`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `keyword_for(pattern, match_key=None)` | 登録語を Discord のキーワードにする（ASCII 英数字と半角スペースだけの語はそのまま単語単独、ASCII の記号を含む語は `*語*`、日本語など非 ASCII を含む語は Moriq の照合キー `match_key`（正規化後のコンパクト形）を `*語*` の部分一致。`*` や `\` を含む語・制御/不可視文字・60 文字超過は `(None, スキップ理由)`） |
| `build_keyword_plan(entries, *, limit=MAX_KEYWORDS_TOTAL)` | 登録一覧から同期するキーワードを選び、正規表現・使えない文字・文字数超過・重複・1 ルールあたりの上限（`limit`・既定 1000 語）超過を `KeywordPlan`（件数と例）に集計する |
| `build_exempt_plan(...)` / `build_rule_payload(keywords, ...)` | 除外ロール（フィルタの除外・管理者/Mod・荒らし対策の除外。`@everyone` 除外）と除外チャンネルをまとめ、20 件・50 件を超える分を `dropped_roles` / `dropped_channels` として返す（Cog は超過時に同期を失敗にする）。ルールに送る内容（ルール名・ルール有効・カスタムブロック文・非公開ログチャンネルへの通知アクション）を組み立てる |
| `resolve_managed_rule(rules, *, stored_rule_id, bot_user_id)` / `rule_slot_problem(...)` | 編集・削除してよい専用ルールの判定（保存 ID のルールが名前・作成者とも一致しなければエラー、ルールが消えていれば新規作成、ID 未保存なら管理タグ＋Bot 作成のルールをちょうど 1 つだけ引き継ぐ）。`rule_slot_problem` は KEYWORD ルール 6 個の上限の判定 |
| `await get_settings(db, guild_id)` / `await has_settings(db, guild_id)` | 設定と同期状態の取得（未保存は自動同期 OFF・ルール未作成）/ 行の有無 |
| `await update_settings(db, guild_id, *, enabled, audit, expected_revision=None, changes=None)` | 自動同期 ON/OFF を保存（`revision` を書き込みトランザクション内で照合。`audit` を渡すと `dashboard_audit_logs` にも記録） |
| `await record_sync_success(...)` / `await record_sync_failure(...)` / `await record_rule_removed(...)` / `await clear_missing_rule(...)` | 成功（ルール ID・件数・スキップ理由・最終同期時刻、エラー消去）/ 失敗（最終試行時刻と最終エラーだけ更新し、前回の成功状態は残す）/ 管理ルール削除（ルール ID と件数をクリア）/ Discord 上に既に無い管理ルールの保存状態（ルール ID・件数）だけを片付ける（最終同期時刻は変えない） |
| `NORMALIZATION_NOTE` / `SKIP_REASON_LABELS` | Discord AutoMod は崩し書きを正規化しないことの補足文 / スキップ理由の日本語ラベル |

## services/tickets.py — チケット

- **機能概要**: チケットパネルの設定、チケットの作成・照会・終了、パネルごとの連番、事前フォーム（作成前の質問と回答）、自動クローズ（無反応 N 時間で事前通知 → 猶予 M 時間後にクローズ）の設定と期限判定、Web ダッシュボードからの返信設定（opt-in・既定 OFF）と本文の整形を扱う。チャンネル作成・権限設定・通知・返信の送信とクローズの実行は Cog 側。
- **利用元**: `cogs/tickets/` / Web。
- **扱うテーブル**: `ticket_panels` / `tickets` / `ticket_autoclose_settings` / `ticket_web_reply_settings`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await create_panel(db, ..., title=None, description=None)` / `await get_panel(db, message_id)` | パネルの保存・取得（タイトル・説明文は空なら既定値） |
| `await get_panel_by_channel(db, guild_id, channel_id)` / `await list_panels(db, guild_id)` | チャンネルの最新パネル・ギルドのパネル一覧（`/ticket edit` の候補） |
| `await update_panel(db, message_id, *, guild_id, title=None, description=None, support_role_ids=None, expect_support_role_ids=None, audit=None)` | パネルの部分更新。別ギルド・存在しないパネルは `None`、`expect_support_role_ids` の不一致（同時編集）は `ValueError`。`audit` を渡すと同じトランザクションで監査ログに記録する |
| `clean_title` / `clean_description` / `panel_text` | タイトル・説明文の検証（`clean_title` は空なら既定のタイトル、`clean_description` は空文字）。`panel_text` が表示用に既定の文面を補い、保存値が壊れていても例外を出さない |
| `evaluate_support_roles(roles, *, bot_top_position=None, bot_top_name=None, actor_top_position=None, actor_top_name=None, actor_is_owner=False)` | サポートロールの拒否（`missing` / `everyone` / `managed` / `blocked_permission`）と警告（`dangerous` / `above_bot` / `above_actor`）を、ロール状態の辞書から判定する純粋関数。`SUPPORT_ROLE_BLOCKED_PERMISSIONS` は `administrator` だけ（参照ロールなので他の強い権限は警告） |
| `describe_support_role(code, data)` | 判定結果 `(コード, 値)` を利用者向けの日本語にする（Bot と Web で同じ文面を共有） |
| `support_role_problems_from_snapshot(snapshot, role_ids, *, bot_top_name=None)` | `bot_bridge` のスナップショットからロール状態を組み立て、`evaluate_support_roles()` と同じ基準で `(保存できない問題, 警告)` を返す（Web 用。スナップショット無し・権限の型不正は fail-closed、実行者階層 `above_actor` は見ない） |
| `await next_number(db, message_id)` | 連番を原子的に 1 つ進める |
| `await open_ticket(db, *, guild_id, channel_id, user_id, form_answers=None)` | チケット作成（既に開いていれば `None`）。`last_activity_at` を作成時刻で初期化し、事前フォームの回答を `form_answers` に保存する |
| `await get_open_by_user` / `await get_by_channel` / `await get_ticket_by_id` / `await list_open_tickets(db, guild_id, *, limit=MAX_LISTED_OPEN_TICKETS)` / `await open_count` | 照会（`get_ticket_by_id` は Web 返信の対象確認、`list_open_tickets` は Web の対応中チケット一覧） |
| `await close_ticket(db, channel_id, closed_by, *, audit=None)` | 一度きりの終了（`closed_by=None` は自動クローズ。`autoclose_state = closing` の行は閉じない。`audit` を渡すと同じトランザクションで監査ログに記録） |
| `await open_ticket_channels(db)` | 開いているチケットのチャンネル ID 一覧（活動監視のキャッシュ復元用） |
| `await claim_autoclose_close(db, channel_id, *, claim_token, expected_warned_at, expected_activity)` / `await release_autoclose_claim(db, channel_id, *, claim_token)` / `await finish_autoclose_close(db, channel_id, *, claim_token, closed_by, audit=None)` | 自動クローズの終了処理を 1 回だけ予約（活動・無効化・手動終了があれば失敗）→ 確定（成功で `pending_delete`）。確定時にも設定が有効かを確かめ、無効なら予約を外して閉じない |
| `await finish_autoclose_delete(db, channel_id)` / `await defer_autoclose(db, channel_id, *, until)` | チャンネル削除待ち（`pending_delete`）の印を消す・スキップしたチケットを再試行時刻まで待たせる（上限枠を埋めない） |
| `await touch_activity(db, channel_id, *, at=None)` | 開いているチケットの最終活動時刻を更新し、事前通知の印・進行中の自動クローズの予約・再試行時刻を解除する（活動があればクローズを取り消す） |
| `await mark_autoclose_warned(db, channel_id, *, at=None, expected_activity=None, audit=None)` | 事前通知を送った印を付ける。`expected_activity` と最後の活動時刻が変わっていたら書かない（通知中の活動で誤クローズしない） |
| `await autoclose_due(db, *, now=None, limit=AUTOCLOSE_BATCH_LIMIT)` | 自動クローズの対象（`action` は `warn`（事前通知）/ `close`（猶予後）/ `delete`（削除待ちの再試行））を返す。期限を SQL（`julianday`）で絞り込んで上限件数だけを読み、ギルド設定が ON のチケットだけが対象。壊れた時刻はスキップし、`closing` のまま 10 分を超えた予約は戻す |
| `await record_autoclose_skip(db, ticket, *, stage, reason, message=None)` | 自動クローズのスキップ理由（`channel_missing` / `missing_permission` / `transcript_failed` など）を監査ログへ記録する |
| `await get_autoclose_settings(db, guild_id)` / `await update_autoclose_settings(db, guild_id, *, enabled=None, inactivity_hours=None, grace_hours=None, expect_revision=None, updated_by=None, audit=None)` | 自動クローズ設定（既定 OFF・無反応 48 時間・猶予 24 時間）の取得・保存。時間は 1〜720 時間にクランプし、`expect_revision` の不一致（同時編集）は `RevisionConflict` |
| `parse_autoclose_hours(value, *, default, label)` / `clamp_autoclose_hours(value, *, default)` | 時間の検証（範囲外はクランプ・数値でない入力は `ValueError`）と、保存値用の非例外クランプ |
| `clean_form_question(raw)` / `clean_form_questions(items)` / `clamp_form_max_length(value, style)` / `form_questions_json` / `form_question_lines` | 事前フォームの質問の検証（最大 5 問・質問文 45 文字・形式 `short`/`paragraph`・文字数上限は短文 1〜256 / 長文 1〜4000 にクランプ・例文 100 文字）と JSON 化・表示文の組み立て |
| `clean_form_answers(questions, values)` / `form_answers_json` / `form_answer_fields(answers, *, value_limit=1024, total_limit=5200)` | 回答の検証（必須の空回答は `ValueError`・質問の上限にクランプ）・JSON 化・Embed フィールドの組み立て（Embed の合計文字数を超えないよう切り詰め） |
| `await get_web_reply_settings(db, guild_id)` / `await update_web_reply_settings(db, guild_id, *, enabled=None, expect_revision=None, updated_by=None, audit=None)` | Web 返信設定（既定 OFF）の取得・保存。`expect_revision` の不一致は `RevisionConflict`、`before`/`changes` はトランザクション内の確定値 |
| `clean_web_reply_body(body)` / `clean_staff_name(name)` / `web_reply_content(actor_name, body)` | Web 返信本文の整形（空は `ValueError`・改行統一・制御文字除去・1,800 文字にクランプ）・スタッフ表示名（50 文字）・送信本文（`AllowedMentions.none()` は Cog 側） |
| `await unclaim(db, channel_id, user_id, *, force=False)` | 担当を外す（`unclaimed` / `not_claimed` / `other` / `missing` / `closed`）。`force=True` で管理者が他人の担当も解除 |
| `channel_name(username, number)` | `ticket-0001-name` を生成 |

## services/polls.py — 投票

- **機能概要**: 投票の作成、単一/複数選択のトグル投票、集計、締切を扱う。選択肢は最大 5 個で `a`〜`e` の固定 ID を持つ。
- **利用元**: `cogs/polls.py` / Web。
- **扱うテーブル**: `polls` / `poll_votes`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `parse_options(raw)` | `\|` / 改行区切りの文字列 → 2〜5 個の選択肢（`ValueError`） |
| `await create(db, ..., duration_seconds=None, now=None)` / `await get(db, message_id)` | 保存・取得（`duration_seconds` で `ends_at` を計算） |
| `await toggle_vote(db, message_id, user_id, option_id)` | 投票の追加/取消（`added` / `removed` / `invalid` / `ended`） |
| `await counts` / `await voters` / `await total_voters` | 集計 |
| `await end(db, message_id)` | 一度きりの締切 |
| `await due(db, *, now, limit)` | 締切時刻が来た未終了の投票（自動締切用） |
| `deadline_after(seconds, *, now)` | 今から `seconds` 秒後の締切時刻（UTC ISO 8601・純粋関数） |
| `result_lines(poll, counts, *, total)` | 表示用の `(選択肢, 票数, 割合)` |

## services/reminders.py — リマインダー

- **機能概要**: リマインダーの登録・一覧・取消・期限判定・送信済み記録。期限は UTC の ISO 8601。
- **利用元**: `cogs/reminders.py` / Web。
- **扱うテーブル**: `reminders`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await create(db, ...)` | 登録（1 人 25 件まで、`ValueError`） |
| `await list_active(db, user_id, *, limit)` | 未送信・未取消の一覧（期限順） |
| `await cancel(db, reminder_id, user_id)` | 本人のものだけ取消 |
| `await due(db, *, now, limit)` | 期限が来た未送信のもの |
| `await mark_sent(db, reminder_id)` | 送信済みにする（一度きり） |
| `due_iso` / `clean_content` | 期限計算と内容検証 |

## services/tags.py — カスタムタグ

- **機能概要**: サーバーごとの定型文の登録・取得・一覧・削除と利用回数。
- **利用元**: `cogs/tags.py` / Web。
- **扱うテーブル**: `tags`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await set_tag(db, ...)` | 登録・更新（upsert、200 個まで） |
| `await get_tag` / `await list_tags` | 取得・一覧 |
| `await delete_tag(db, guild_id, name)` | 削除（存在しなければ `False`） |
| `await increment_uses(db, guild_id, name)` | 利用回数 +1 |
| `clean_name` / `clean_content` | 入力検証 |

## services/autoresponder.py — キーワード自動応答

- **機能概要**: ギルドごとの自動応答設定（既定 OFF・opt-in）とルールの登録・照合・変更・削除。返信本文はタグと同じ変数構文（`{user}` `{mention}` `{server}` `{channel}`）を展開する。
- **利用元**: `cogs/autorespond.py` / Web。
- **扱うテーブル**: `autoresponder_settings` / `autoresponder_rules`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await get_settings` / `await has_settings` | 設定の取得（未保存なら既定値＝OFF・revision 0） |
| `await update_settings(db, guild_id, *, expected_revision, changes, audit, **fields)` | 設定の保存。`revision` を +1 し、`expected_revision` が古ければ `RevisionConflict` |
| `await list_rules` / `await get_rule` | ルールの一覧・取得（登録順・別ギルドは見えない） |
| `await add_rule` / `await update_rule` / `await remove_rule` | ルールの追加・変更・削除（検証・重複・50 件上限・設定の `revision` を +1） |
| `await increment_hits` | 実際に返信した回数を +1 |
| `validate_trigger_type` / `validate_trigger` / `clean_reply` / `clamp_cooldown` | 入力検証（正規表現は `ngword.validate_regex` の ReDoS 静的検査を再利用） |
| `matches_rule` / `find_match` / `render_reply` / `preview` | 照合・最初の 1 件・変数展開・判定テスト用のプレビュー |
| `channel_excluded` / `author_blocked` | 除外チャンネル（スレッドは親）・除外/許可ロールの判定 |

## services/afk.py — AFK

- **機能概要**: ギルドごとの AFK 状態（理由・開始時刻）の保存・取得・解除。
- **利用元**: `cogs/afk.py` / Web。
- **扱うテーブル**: `afk_states`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await set_afk(db, guild_id, user_id, reason)` | 登録・上書き |
| `await get_afk(db, guild_id, user_id)` | 取得 |
| `await clear_afk(db, guild_id, user_id)` | 解除し、解除前の状態を返す |
| `await increment_mention(db, guild_id, user_id)` | 離席中のメンション件数を +1 し、増加後の件数を返す |
| `format_elapsed(seconds)` / `summary(state, *, now)` | 「12分」「1時間5分」の整形と「離席時間: … ／ 離席中のメンション: …件」の文面（純粋関数） |
| `clean_reason` | 理由の検証（既定値あり） |

## services/event.py — イベント募集（RSVP）

- **機能概要**: ギルドごとの設定（ON/OFF（既定 OFF）・既定のリマインド・タイムゾーン・`revision`）、イベントの作成・取得・一覧・編集・締切・中止・削除、参加状態の更新（`going` / `maybe` / `cancel`）と定員超過時のキャンセル待ち・空きが出たときの古い順の繰上げ、開始前リマインドの期限判定と 1 回だけの送信権、開始時刻を過ぎたイベントの自動締切を扱う。
- **利用元**: `cogs/event.py`（`/event`・参加ボタン・確認ボタン・20 秒ごとのループ）/ Web（`web/routes/event.py`・`main.web_action` の `event.create` / `event.close` / `event.cancel` / `event.remind`）。
- **扱うテーブル**: `event_settings` / `events` / `event_rsvps`。
- **既定**: OFF・既定のリマインド 15 分前（0 でなし・0〜1440 分）・タイムゾーン `Asia/Tokyo`・定員 0（無制限・1〜100 人）・同時開催はギルド 25 件・1 ホスト 5 件まで。開始日時は現在より後（1 分以上の先）・1 年以内。

### 公開関数

| 関数 | 説明 | 主な引数 / 戻り値 |
| --- | --- | --- |
| `clean_title` / `clean_description` / `clean_capacity` / `clean_reminder_minutes` / `validate_timezone` | 入力の検証（タイトル 1〜100 文字・1 行 / 説明 0〜1000 文字・改行可 / 定員 0 または 1〜100 / リマインド 0〜1440 / IANA タイムゾーン名）。制御文字・範囲外は `EventError`（`ValueError` の派生） | → `str` / `int` |
| `parse_starts_at(value, *, timezone, now)` | 開始日時の入力をギルドのタイムゾーンで解釈して UTC の ISO 8601 に変換（`2026-12-26 21:00`・スラッシュ・全角・オフセット付き ISO 8601 に対応。過去・1 年超は拒否） | → `str` |
| `get_settings` / `save_settings` | 設定の取得（未保存は既定 OFF）・部分更新（`expected_revision` で同時編集を検出。`flip_enabled=True` はトランザクション内の最新値を反転。変化が無ければ書き込まない。変わった項目 `{キー: {old, new}}` を返す） | → `EventSettings` / `tuple[EventSettings, dict]` |
| `create_event` / `get_event` / `get_event_by_message` / `delete_event` | イベントの登録（opt-in・件数上限・入力検証をトランザクション内で確認）・取得（ID / メッセージ ID）・後始末の削除 | → `Event` / `Event \| None` / `bool` |
| `list_events` / `summary` / `count_active` | イベント一覧（これから始まるものを先に・開始が近い順、残り枠へ過去分を新しい順。上限は先に未来分へ当てる。中止を含めるか選択可）・件数（全件・受付中・これから。上限に左右されない集計）・受付中の件数（ギルド / ホスト別） | → `list[Event]` / `EventSummary` / `int` |
| `update_event` / `close_event` / `cancel_event` | 受付中のイベントの変更（変更したら `revision` +1・開始時刻を変えたら `reminded_at` を NULL と進捗 0 に戻す・定員を現在の参加者未満にできない・定員を増やす／無制限にしたらキャンセル待ちを古い順に繰り上げて DM 用に ID を返す）・締切（受付中のみ）・中止（`cancelled_at` / `cancelled_by`）。`expected_revision` で同時編集を検出。締切・中止・変更は `display_pending = 1` を立て、メッセージ更新の再試行に使う | → `tuple[Event, list[int]]` / `Event \| None` |
| `set_rsvp(db, event_id, user_id, action, *, now)` | 参加状態の更新（`action` は `going` / `maybe` / `cancel`）。定員に達していれば `going` は `waitlist`、空きがあれば待ち行列を先に古い順に 1 人ずつ繰り上げて `promoted` で返す（キャンセル待ちの順番は**並んだ時刻** `created_at` の古い順で、`maybe` 時代の古い時刻で先頭に割り込めない）。`going` の取り消し・仮参加への変更で空いた枠も同様。中止・締切・開始時刻経過は `closed`、無効化後の新規参加は `disabled`、未登録の取り消しは `not_joined`、存在しないイベントは `missing` | → `RsvpResult` |
| `counts` / `attendees` / `participants` | 状態ごとの人数・参加者のユーザー ID（状態を省くと全員・参加順）・状態ごとの参加者一覧 | → `RsvpCounts` / `list[int]` / `dict[str, list[int]]` |
| `reminder_due_at` / `due_reminders` / `claim_reminder` / `release_reminder` / `mark_reminded` | リマインド時刻の計算・期限到来分の取得（`open` / `closed` かつ未送信・中止は除く）・条件付き UPDATE で 1 回だけ送信権を取る・失敗時の解放・手動送信の記録 | → `datetime \| None` / `list[Event]` / `bool` |
| `advance_reminder_progress` / `reset_reminder_progress` | 分割送信したリマインドの進捗（先頭から送り終えた人数 `reminder_sent_count`）を進める・手動送信の前に 0 に戻す | → `int` / `None` |
| `pending_display_events` / `clear_display_pending` | 募集メッセージの表示更新が失敗して未反映（`display_pending = 1`）のイベントの取得・更新成功時の解除 | → `list[Event]` / `None` |
| `close_due` | 開始時刻を過ぎた `open` のイベントを `closed` にして、変更したイベントを返す | → `list[Event]` |

- 公開定数: `STATUS_OPEN` / `STATUS_CLOSED` / `STATUS_CANCELLED`・`RSVP_GOING` / `RSVP_MAYBE` / `RSVP_WAITLIST`・`MAX_TITLE=100` / `MAX_DESCRIPTION=1000` / `MAX_CAPACITY=100` / `MAX_REMINDER_MINUTES=1440` / `MAX_ACTIVE_PER_GUILD=25` / `MAX_ACTIVE_PER_HOST=5`。
- `discord` を import しない。Discord の投稿・ボタン・DM・Embed は Cog 側で行う。

## services/giveaway.py — 抽選

- **機能概要**: 抽選の作成・参加・期限判定・締切・当選者決定。
- **利用元**: `cogs/giveaway.py` / Web。
- **扱うテーブル**: `giveaways` / `giveaway_entries`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await create(db, ...)` / `await get(db, message_id)` | 保存・取得 |
| `await join(db, message_id, user_id)` | 参加（`joined` / `already` / `ended` / `missing`） |
| `await leave(db, message_id, user_id)` | 参加の取り消し（`left` / `not_joined` / `ended` / `missing`） |
| `await entries` / `await entry_count` | 参加者 |
| `await due(db, *, now, limit)` | 期限が来た未終了の抽選 |
| `await finish(db, message_id)` | 一度きりの締切 |
| `pick_winners(candidates, count, *, rng)` | 重複なしの当選者決定（純粋関数） |

## services/tools.py — 便利ツールのロジック

- **機能概要**: サイコロ表記の解析と実行、候補選択、コイントス、Embed 内容の検証。すべて Discord 非依存。
- **利用元**: `cogs/tools.py` / Web。
- **扱うテーブル**: なし。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `roll_dice(notation, *, rng)` | `2d6+3` 形式の実行（上限 100 個 / 1000 面） |
| `parse_choices(raw)` / `choose(raw, *, rng)` | 候補の検証と選択 |
| `flip_coin(*, rng)` | 表 / 裏 |
| `parse_color(text)` | `#RRGGBB` などを整数へ |
| `normalize_embed(*, title, description, color, footer)` | 長さ・色の検証 |

## services/bot_bridge.py — Bot 状態のブリッジ

- **機能概要**: 同一プロセスで動く Bot と Web の間で、スナップショット（`ready`・`gateway_connected`・`user`・ギルド一覧・チャンネル（`type` / `private` / `nsfw` / `restricted`）・ロール・`latency_ms`・更新時刻）を共有する。`services/` の `discord` 非依存ルールを守るため、Bot 側が dict を組み立てて渡し、ここは保持と取り出しだけを行う。
- **鮮度（stale）**: `set_snapshot()` は `updated_at`（表示用の ISO 時刻）と単調時計の記録を更新し、`snapshot_status()` は **20 秒ごとの更新が `SNAPSHOT_TTL_SECONDS`（90 秒）を超えて途絶えたら `stale: True`・実効 `ready: False`** を返す（生の値は `snapshot_ready`）。経過時間は壁時計の巻き戻りに影響されないよう `time.monotonic()` で判定する。
- **ゲートウェイ接続**: `main.DiscordBot` の `on_ready` / `on_resumed` / `on_disconnect`（と `close`）が `set_gateway_connected()` でライブ状態を即時更新し、20 秒の更新を待たずに切断（`False`）・RESUME 完了（`True`）を反映する。`gateway_connected: False` は実効 `ready: False`。`/api/status`・ダッシュボード・`deploy/healthcheck.sh` はこの実効値を使う。
- **操作ランナー**: Web から Bot 側の処理を呼ぶための `ActionRunner`（`async (name, payload) -> dict`）を登録できる。`main.run_bot_and_web()` が `main.web_action()` を登録し、**`backup.create`（ライブ状態から `snapshot_payload()` を作って保存）** と **`config.changed`（Web から保存した設定の Cog キャッシュを捨てる）** を実行する。Bot 未起動（Web 単体起動・テスト）では `run_action()` が `BotUnavailable` を送出し、呼び出し側は画面に理由を出す（設定の保存自体は DB に直接行うので成功する）。
- **利用元**: `main.py`（20 秒ごとに更新・操作ランナーを登録） / `web/app.py`。
- **扱うテーブル**: なし（メモリ）。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `set_snapshot(dict, now=None)` | 最新スナップショットを差し替える（`updated_at` を記録） |
| `get_snapshot()` | 最新スナップショット（未接続なら `ready: False`） |
| `snapshot_status(now=None, ttl_seconds=None)` | 鮮度とゲートウェイ接続を反映した実効 `ready`・`stale`・`age_seconds`・`snapshot_ready`・`gateway_connected`・`updated_at`・`latency_ms` を返す |
| `snapshot_age_seconds()` / `snapshot_is_stale()` | 最終更新からの経過秒数（未更新・読めないなら `None`。本番は単調時計）と TTL 超過の判定 |
| `set_gateway_connected(bool\|None)` / `gateway_connected()` | ゲートウェイ接続のライブ状態（on_ready / on_resumed で `True`、on_disconnect / close で `False`）の更新・取得 |
| `set_action_runner(runner)` / `has_action_runner()` | Bot 側の操作ランナーの登録・解除・有無 |
| `run_action(name, payload)` | Bot 側の操作を実行（未登録なら `BotUnavailable`） |
| `notify_config_changed(module, guild_id)` | Bot の設定キャッシュを破棄（未起動でも例外にしない） |
| `started_at()` / `uptime_seconds()` | プロセス起動時刻と稼働秒数 |
| `guild_ids()` / `find_guild(guild_id)` | スナップショット内のギルド ID・ギルド情報 |

## services/command_stats.py — コマンド実行統計

- **機能概要**: コマンド 1 実行ごとに `(日付, ギルド, コマンド)` の成功・失敗を加算する。プレフィックスとスラッシュの二重計上を避けるため、`main.py` 側で `on_command_completion` / `on_app_command_completion` を分けて記録する。
- **利用元**: `main.py` / `web/`。
- **扱うテーブル**: `command_stats`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `record(db, guild_id, command, success=True)` | 1 回分を upsert |
| `totals(db, guild_id, days=30)` | 成功・失敗の合計 |
| `top_commands(db, guild_id, days=30, limit=10)` | 利用回数順と成功率 |

## services/analytics.py — 統計集計

- **機能概要**: 検知の日別件数と誤検知解除、処罰種別・検知ルールの内訳、チケットの状態と担当者別、投票・抽選・タグ・リマインダーの利用状況を集計する。Web 統計画面と JSON API の両方が使う。
- **利用元**: `web/`。
- **扱うテーブル**: `detections` / `punishments` / `tickets` / `polls` / `poll_votes` / `giveaways` / `giveaway_entries` / `tags` / `reminders` / `rolepanel_panels` / `backups`（すべて読取）。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `day_range(days)` | 連続した日付の並び（グラフのゼロ埋め用） |
| `detection_daily(db, guild_id, days=30)` | 日別の検知件数・解除件数 |
| `punishment_breakdown(db, guild_id, days=30)` | 処罰種別の内訳 |
| `detection_rules(db, guild_id, days=30)` | 検知ルール別の件数 |
| `ticket_summary(db, guild_id, *, include_staff=True)` | 対応中 / 終了 / 未担当 / 担当者別。`include_staff=False` は担当者別の GROUP BY を行わない（一覧は空・ログ画面用） |
| `usage_summary(db, guild_id)` | 投票・抽選・タグ・リマインダーなどの件数 |
| `summary(db, guild_id, days=30)` | 上記をまとめた dict（統計画面・API 用） |
| `overview_counts(db, guild_id, days=7)` | 概要カード用の軽い集計（検知・処罰・対応中チケットの 3 つだけ）。日付は統計画面と同じく「今日まで」で数える |

## services/dashboard.py — 設定変更監査ログ

- **機能概要**: Web ダッシュボードから設定を変更した記録（操作した人・操作・内容・日時）を残す。失敗した保存は記録しない。
- **利用元**: `web/`。
- **扱うテーブル**: `dashboard_audit_logs`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `record(db, guild_id, actor, action, detail)` | 監査ログを 1 件追加 |
| `list_logs(db, guild_id=None, *, limit=50, query=None, since=None, offset=0)` | 新しい順に一覧（キーワード・期間・ページング。ギルド省略で全件） |
| `count_logs(db, guild_id=None, *, query=None, since=None)` | 絞り込み条件に合う総件数 |
| `action_label(action)` | `settings.update` などの内部キーを日本語ラベルにする（未知のキーはそのまま） |

## services/info.py — 情報・統計

- **機能概要**: `/ping` 用の DB 応答時間、`/userinfo` 用の処罰件数集計、稼働時間の表示。
- **利用元**: `cogs/info.py` / Web。
- **扱うテーブル**: `punishments`（読取のみ）。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await db_latency_ms(db, *, repeats)` | `SELECT 1` の往復時間（ミリ秒） |
| `await punishment_summary(db, guild_id, user_id)` | 合計・警告数・最終日時 |
| `format_uptime(seconds)` | `1日 2時間 3分` 形式 |

---

## services/lockdown.py — 緊急ロックダウン

- **機能概要**: 緊急ロックダウンの復旧情報をギルド単位で保存する。チャンネル権限を変える前に「変更前の `@everyone` の `send_messages`」を保存し、解除時はその値だけを戻す。有効なロックダウンはギルドごとに 1 件。あわせて、そのロックダウンで Moriq が設定した Discord 純正の Incident Actions（招待の一時停止・DM 制限）の項目・期限・未解除の項目を `incident_actions`（JSON）に記録する。**最大 24 時間**（`INCIDENT_ACTIONS_MAX_HOURS`）に丸め、解除時は Moriq が設定した項目だけを `None` で戻す。
- **利用元**: `cogs/antiraid/` / Web。
- **扱うテーブル**: `lockdowns`（`incident_actions` 列はスキーマ v33）。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await begin(db, guild_id, previous)` | ロックダウンを開始（すでに有効なら `None`）。権限の取得〜変更を含めて排他するため、呼び出し側で `guild_lock()` を取ってから呼ぶ。新しい世代では `incident_actions` を空に戻す |
| `await get_active(db, guild_id)` | 有効なロックダウンを取得（`incident_actions` を含む） |
| `await get_latest(db, guild_id)` | 有効・解除済みを問わず、そのギルドのロックダウン行を取得 |
| `await set_panel_message(db, guild_id, message_id)` | 解除パネルのメッセージ ID を記録 |
| `await set_incident_actions(db, guild_id, *, started_at, incident_actions)` | その世代の有効なロックダウンに Incident Actions の記録を保存（世代が一致したときだけ `True`） |
| `guild_lock(guild_id)` | そのギルドの開始・解除を排他する `asyncio.Lock`（解除は復元 → `finish()` まで保持） |
| `await finish(db, guild_id, *, remaining, started_at, keep_active)` | 復元結果を保存（失敗分が残れば有効なまま保持）。`started_at` を渡すとその世代の行だけを更新し、古い解除が新しいロックダウンを消さない（更新できたら `True`）。`keep_active=True` はチャンネルは戻せても Incident Actions が未解除のときに有効なまま残す |
| `coerce_incident_hours(value, *, default)` | Incident Actions の有効時間（時間）を 1〜24 に丸める（整数でなければ `ValueError`） |
| `incident_until(hours, *, now)` | 今から指定時間後（最大 24 時間）の aware な UTC 日時を返す |
| `incident_action_labels(keys)` | Incident Actions の内部キー（`invites` / `dms`）を日本語ラベルにする |
| `incident_actions_expired(record, *, now)` | 記録した期限（`until`）を過ぎているか（期限切れは Discord 側で自動解除済みとして扱い、解除を詰まらせない） |

## services/update.py — 自己更新（`/update` 用）

- **機能概要**: オーナー専用 `/update` から呼ぶ `git pull --ff-only` の実行と結果分類。「すでに最新」「更新された」「失敗」を区別し、失敗は理由（未コミット変更・コンフリクト・認証・ネットワーク・fast-forward 不可）を日本語にして返す。`requirements*.txt` / `constraints.txt` が変わっていれば `pip install -r`（`constraints.txt` があれば `-c constraints.txt` 付き）も実行する。あわせて `.env.example` と `.env` を比較し、`.env` に無いキーだけを既定値・説明コメントごと追記する（`sync_env_from_example()`。起動時にも使う）。
- **利用元**: `cogs/owner.py`（`/update`）・`main.py`（起動時の `sync_env_at_startup()`・再起動は `restart_process()`）。
- **扱うテーブル**: なし。Discord 非依存（サブプロセスとファイル操作だけ）。
- **設計方針**: マージコミットを作らない `--ff-only` のみ。失敗時に例外を投げず `PullResult` / `EnvSyncResult` で返す（Cog 側は Embed にするだけ）。`pip install` が失敗したら **再起動しない**（依存不足のまま起動して落ちるのを防ぐ）。`.env` の補完は既存の値・行に触れず、`.env.example` から消えたキーも削除しない。値は結果に含めない（画面・ログには追加したキー名だけ）。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await git_pull(repo=None, *, timeout)` | `git pull --ff-only` を実行 → `PullResult(ok, already_latest, summary, detail, changed_files)` |
| `is_already_latest(output)` | `Already up to date.` / `Already up-to-date.` の判定 |
| `changed_files_from(output)` | diffstat から変更ファイル名を抽出 |
| `failure_hint(output)` | 失敗出力を日本語の対処案に変換 |
| `await install_requirements(repo=None, *, files, timeout)` | `requirements*.txt` を `pip install -r`（`constraints.txt` があれば `-c constraints.txt`）→ `InstallResult(ok, summary, detail)` |
| `sync_env_from_example(repo=None, *, example_name, env_name)` | `.env.example` にあり `.env` に無いキーだけを追記 → `EnvSyncResult(ok, added_keys, summary, detail, skipped, malformed_keys)`。差分なし・`.env` / `.env.example` 不在は `ok=True`（不在は `skipped=True` で案内を返す）、読み書き失敗は `ok=False` |
| `repo_root()` | このリポジトリのルート |

- `PullResult.requirements_changed` は変更ファイルに `requirements*.txt` / `constraints.txt` が含まれるか、`PullResult.commit_range` は `Updating a1b2c3..d4e5f6` の出力から作る。
- `EnvSyncResult.added_keys` は追加したキー名だけ（値は持たない）。`changed` は追加の有無、`skipped` は `.env` / `.env.example` が無くて補完できなかったか（案内を表示する）、`malformed_keys` は値が正しく閉じていない等で追加できなかったキー名（画面・ログにキー名だけを出す）。既存キーは `KEY=` の空値でも「あり」と判定し、`export KEY=...`・`KEY = value`・`'KEY'=value`（python-dotenv と同じ）・値に `=` / `#` / クォート / スペース・タブを含む行・複数行クォートを壊さない。追記はキーと値の原文（クォート・行内の空白を含む）をそのまま写し、複数行の既定値は続きの行ごと写す。クォートの後に別の代入が続くなど正しく閉じていない項目と、dotenv が読めても `os.environ` に置けない名前（空・`=`・NUL を含む）や NUL を含む値（複数行の続きも含む）の項目は書き込まない（`malformed_keys` に残す。空のキー名 `''=...` は `''` として残す。ただし同じキーの有効な宣言を追加した場合は出さない）。書き込みは同一ディレクトリの一時ファイル → `0o600` → `os.replace()`（`.env` がシンボリックリンクなら実体を更新）。読んだ後と置換の直前にリンク先（通常ファイルがシンボリックリンクに変わる場合も含む）と中身が変わっていないかを確かめ、変わっていれば最新の状態から 1 回だけやり直す。置換直前の確認で読み取りエラーになった場合は「書き換わった」ではなく「読み込めませんでした」として返す（外部の書き手との厳密な排他ではなくベストエフォート）。

## 命名・衝突防止メモ

- テーブル名・カラム名は機能名で一意にする。スキーマ変更は `services/database.py` のモジュール変数 `MIGRATIONS` にバージョンを追記し、既存 DB の移行手順を PR に書く。
- 同じテーブルを複数のサービスから直接触らない。所有するサービスを 1 つ決め、他はそのサービス経由で読み書きする。
- `services/` に `discord` を import しない（Web ダッシュボードと共有するため）。`tests/test_structure.py` が機械的に検査する。
