# services/ — ビジネスロジック・DB 操作層

**Discord 側の Cog と、将来の Web ダッシュボード（`web/`）の両方から使う共通ロジックを置く場所です。**

> 第 1 弾実装に合わせて更新済み。サービスを追加・変更・削除したら、**同一コミット / PR 内で**このファイルを更新してください（[`../AGENTS.md`](../AGENTS.md) 第 1 章・第 2 章）。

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
- **書き込みは必ず `db.transaction()`（または `db.write()`）を通す。** 接続は全サービスで 1 本を共有するため、モジュールごとの `asyncio.Lock` では `BEGIN` / `commit()` / `rollback()` を排他できない（別サービスの `commit()` が進行中の書き込みを確定し、`BEGIN` が `OperationalError` になる）。読み取りは `db.conn` を直接使ってよい。
- **トランザクション内で他のサービス関数や `db.write()` を呼ばない。** `transaction()` は接続単位のロックを取るため、ブロック内で書き込み系サービス（例: `backup.create_snapshot()`）を呼ぶと同じロックを再取得しようとして停止する。ブロック内は取得した `conn` で SQL を実行し、他のサービスはブロックの外で呼ぶ。
- 日時は `datetime.now(UTC)` の ISO 8601 文字列で保存する（`datetime.utcnow()` は使わない）。
- 公開関数には型ヒントを付け、戻り値は Discord 側で扱いやすい `dataclass` / `dict` にする。discord.py のオブジェクトを引数・戻り値にしない。

---

## サービス一覧

| ファイルパス | 機能概要 | 主に扱うテーブル | 利用元（Cog / Web） | 備考 |
| --- | --- | --- | --- | --- |
| `services/database.py` | SQLite 接続・PRAGMA・マイグレーション・トランザクション・`VACUUM INTO` バックアップ | 全テーブル / `schema_version` | 全 Cog / Web | 接続の唯一の入口 |
| `services/tuning.py` | 第 1 弾の暫定数値（Heat 配点・しきい値・プリセット倍率・レイド/Anti-Nuke 閾値など）を 1 か所に集約 | なし | 全サービス | **暫定値**。SPEC 第 11 章 #1 の決定後にここだけ直す |
| `services/guild_settings.py` | ギルド設定（プリセット・ドライラン・ログ CH・管理者/Mod ロール・除外ロール・隔離ロール・数値上書き） | `guild_settings` | `cogs/setup.py` / `cogs/admin.py` / `cogs/antiraid.py` / Web | `get_settings` は未保存なら既定値を返す（書き込まない） |
| `services/heat.py` | Heat の加算・減衰・段階決定・プリセットしきい値 | `heat_state` | `cogs/antiraid.py` / Web | `Stage`（`none`〜`ban`） |
| `services/antispam.py` | メッセージ 1 件のスパムシグナル（招待・リンク・メンション・絵文字・連投・類似文）— 純粋関数 | なし | `cogs/antiraid.py` / Web | Discord 非依存 |
| `services/raid.py` | 参加急増（レイド）判定・JoinGate 条件判定 — 純粋関数 | なし | `cogs/antiraid.py` / Web | Discord 非依存 |
| `services/antinuke.py` | 監査ログの危険操作判定（大量削除・大量 BAN/Kick・管理者付与）— 純粋関数 | なし | `cogs/antiraid.py` / Web | Discord 非依存 |
| `services/moderation.py` | 警告・処罰履歴の記録 / 照会、タイムアウト上限クランプ | `punishments` | `cogs/admin.py` / `cogs/antiraid.py` / Web | 履歴は新しい順 |
| `services/detections.py` | 荒らし検知ログの記録と誤検知解除（`released_at` は一度きり） | `detections` | `cogs/antiraid.py` / Web | 解除 Button の状態 |
| `services/setup_sessions.py` | `/setup` ウィザードの進行状態（`message.id` キー、JSON ドラフト） | `setup_sessions` | `cogs/setup.py` | `cog_unload()` 時に最終更新から 24 時間を超えた行を掃除 |
| `services/lockdown.py` | 緊急ロックダウンの復旧情報（ギルド単位で 1 件、変更前の `@everyone` 送信権限） | `lockdowns` | `cogs/antiraid.py` / Web | パネル送信の成否に依存せず先に永続化 |
| `services/view_state.py` | 永続 View の状態（`message.id` キー、種別＋JSON） | `view_states` | `cogs/admin.py` / `cogs/antiraid.py` | 確認 Button・検知ログ・パニックパネル |
| `services/backup.py` | サーバー構成スナップショットの保存・取得 | `backups` | `cogs/admin.py` / `cogs/setup.py` / Web | ペイロードは Cog 側で組み立てる |

## テーブル対応（スキーマ v2・9 テーブル）

| テーブル | 所有サービス | 用途 |
| --- | --- | --- |
| `schema_version` | `services/database.py` | スキーマのバージョン管理 |
| `guild_settings` | `services/guild_settings.py` | ギルド単位の設定（プリセット・ドライラン・ログ CH・ロール・数値上書き） |
| `heat_state` | `services/heat.py` | ユーザーごとの Heat と最終更新時刻 |
| `punishments` | `services/moderation.py` | 警告・処罰履歴（`message_id` で確認メッセージと紐づけ） |
| `detections` | `services/detections.py` | 荒らし検知ログ・誤検知解除（`released_at` / `released_by`） |
| `setup_sessions` | `services/setup_sessions.py` | `/setup` ウィザードの進行状態 |
| `view_states` | `services/view_state.py` | 永続 View の状態（`message.id` キー） |
| `backups` | `services/backup.py` | サーバー構成スナップショット |
| `lockdowns` | `services/lockdown.py` | 緊急ロックダウンの復旧情報（有効なものはギルドごとに 1 件） |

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
| `await schema_version()` | 現在のスキーマバージョン |
| `await pragma(name)` | PRAGMA の値を文字列で取得 |
| `await backup_to(path)` | WAL 中の DB を 1 ファイルへ複製 |
| `transaction()` | 接続単位で排他した書き込みトランザクション。`async with db.transaction() as conn:` で `BEGIN IMMEDIATE` 〜 `commit()` / `rollback()` を 1 本のロックで直列化する（内部で `commit()` するサービス関数の書き込みは巻き戻せない点に注意） |
| `await write(sql, params)` | 1 文だけの書き込みを、他サービスのトランザクションと排他して実行する |

## services/tuning.py — 暫定数値

- **機能概要**: 第 1 弾の暫定数値を 1 か所に集約する。Heat 配点・減衰・標準しきい値・プリセット倍率、スパム判定しきい値、段階的処置の長さ、レイド / JoinGate / Anti-Nuke の閾値、運用上の上限など。
- **利用元**: 全サービス。
- **扱うテーブル**: なし。
- **備考**: 数値は**暫定**（SPEC 第 11 章 #1 などが未決定）。決定後にここだけを直す。

## services/guild_settings.py — ギルド設定

- **機能概要**: ギルド設定の取得・部分更新（upsert）・存在確認・削除。
- **利用元**: `cogs/setup.py` / `cogs/admin.py` / `cogs/antiraid.py` / Web。
- **扱うテーブル**: `guild_settings`。

### 公開関数

| 関数 | 説明 | 主な引数 / 戻り値 |
| --- | --- | --- |
| `get_settings(db, guild_id)` | 設定を取得（未保存なら既定値、DB へは書かない） | `Database, int` → `GuildSettings` |
| `has_settings(db, guild_id)` | 設定行が存在するか | `Database, int` → `bool` |
| `update_settings(db, guild_id, **fields)` | 部分更新（upsert）。未知キー・不正プリセットは `ValueError` | → `GuildSettings` |
| `delete_settings(db, guild_id)` | 設定行を削除 | → `None` |

## services/heat.py — Heat 計算

- **機能概要**: 検知シグナルの重み付け、時間減衰、合計 Heat から段階（`delete`〜`ban`）を決定する。プリセット倍率とギルド単位の上書きに対応。しきい値の昇順検証と、初回 BAN の抑止も行う。
- **利用元**: `cogs/antiraid.py` / Web。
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
| `validate_thresholds(values)` / `sanitize_overrides(overrides)` | しきい値の順序・範囲を検証し、保存済みの不正値を無視 |
| `cap_stage(stage, *, quarantine_available)` | 隔離ロールが無いサーバーでは実行段階をタイムアウトまでに制限 |
| `effective_stage(stage, prior_stages)` | 初回違反で BAN まで飛ばないよう実効段階を丸める。BAN の前提が無ければ DELETE で止めず、未実行の手前の段階（警告 → タイムアウト → 隔離 → Kick）へ進める |

## services/antispam.py — スパムシグナル

- **機能概要**: 1 メッセージから招待リンク・通常リンク・`@everyone`・大量メンション・絵文字過多を抽出し、履歴から連投・類似文を判定する純粋関数群。
- **利用元**: `cogs/antiraid.py` / Web。
- **扱うテーブル**: なし。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `detect_signals(content, *, mention_count, everyone, emoji_count, own_invite_codes)` | 1 メッセージ分の `Signal` 一覧（自サーバーの招待は除外） |
| `count_emojis(content)` | Unicode（ZWJ・肌色・国旗・キーキャップを 1 個と数える）/ カスタム絵文字の数 |
| `extract_invite_codes(content)` / `has_foreign_invite(content, own_codes)` | 招待コードの抽出と他サーバー判定 |
| `detect_rapid(timestamps, now, *, window, threshold)` | 連投判定 |
| `detect_similar(recent_contents, content)` | 類似文の連投判定 |
| `is_similar(a, b, *, ratio)` | 類似度判定 |
| `total_weight(signals, weights=None)` | 合計配点 |
| `combine_rule(signals)` | ルール名（`invite+emoji` など） |

## services/raid.py — アンチレイド

- **機能概要**: 時間窓の参加数からレイドを判定し、JoinGate の条件（新規アカウント・アイコン未設定・不審名）を判定する純粋関数。
- **利用元**: `cogs/antiraid.py` / Web。
- **扱うテーブル**: なし。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `is_raid(join_timestamps, now, *, window, threshold)` | 参加急増の判定 |
| `join_gate_reasons(account_age_days, has_avatar, username, ...)` | 引っかかった理由の一覧 |
| `should_quarantine(reasons)` | 隔離すべきか |

## services/antinuke.py — Anti-Nuke

- **機能概要**: 監査ログの操作種別を危険操作として分類し、時間窓の回数が閾値を超えたかを判定する純粋関数。
- **利用元**: `cogs/antiraid.py` / Web。
- **扱うテーブル**: なし。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `is_dangerous(action)` | 危険操作か（チャンネル/ロールの削除・作成、BAN/Kick、管理者付与） |
| `threshold_for(action)` | 操作ごとの閾値 |
| `is_over_threshold(action, count_in_window)` | 閾値超過か |
| `recent_count(timestamps, now, window)` / `should_trigger(action, timestamps, now, window)` | 時間窓の回数と発動判定 |
| `is_admin_grant(before_administrator, after_administrator)` | 管理者権限の新規付与か |
| `role_update_adds_dangerous_permission(before, after)` | ロール更新で追加された危険権限 |
| `role_update_adds_administrator(before, after)` | ロール更新で `administrator` が新たに付与されたか（Anti-Nuke の「管理者付与」検知はこれだけを使う） |
| `is_safe_role(permissions)` / `action_result(role_stripped, timed_out)` | 剥奪後に残すロールの判定と、実際の処置結果（成功・部分成功・失敗） |

## services/moderation.py — 処罰履歴

- **機能概要**: 警告・処罰履歴の記録と照会、タイムアウト上限（28 日）のクランプ、有効期限の生成。
- **利用元**: `cogs/admin.py` / `cogs/antiraid.py` / Web。
- **扱うテーブル**: `punishments`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await record(db, ...)` | 履歴を 1 件記録し ID を返す |
| `await history_for_user(db, guild_id, user_id, *, limit)` | ユーザー単位の履歴（新しい順） |
| `await recent(db, guild_id, *, limit)` | ギルド全体の最近の履歴 |
| `await enforced_actions(db, guild_id, user_id, *, limit)` | 過去に実行した処置の種類（初回 BAN の抑止に使用） |
| `clamp_timeout_seconds(seconds)` / `clamp_timeout_minutes(minutes)` | 28 日上限にクランプ |
| `expiry_after(seconds, *, now)` | 有効期限の ISO 文字列 |

## services/detections.py — 検知ログ

- **機能概要**: 荒らし検知ログの記録・取得・誤検知解除。`mark_released` は未解除のものだけを更新し、2 回目以降は `False` を返す。
- **利用元**: `cogs/antiraid.py` / Web。
- **扱うテーブル**: `detections`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await record(db, ...)` | 検知を 1 件記録し ID を返す |
| `await get(db, detection_id)` | 検知を取得 |
| `await mark_released(db, detection_id, released_by)` | 一度きりの解除（成功したら `True`） |
| `await recent(db, guild_id, *, limit)` | 最近の検知 |

## services/setup_sessions.py — ウィザード進行状態

- **機能概要**: `/setup` の進行状態（現在ステップ・JSON ドラフト）を `message.id` キーで保存する。
- **利用元**: `cogs/setup.py`。
- **扱うテーブル**: `setup_sessions`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await create(db, *, message_id, guild_id, step, draft)` | セッション作成 |
| `await get(db, message_id)` | セッション取得 |
| `await update(db, message_id, *, step, draft)` | ステップ更新・ドラフトのマージ（`message.id` 単位で直列化） |
| `await delete(db, message_id)` | セッション削除 |
| `await cleanup_old(db, *, hours, now)` | 古いセッションの削除（削除件数を返す） |

## services/view_state.py — 永続 View の状態

- **機能概要**: 確認 Button・検知ログ・パニックパネルの状態を `message.id` キーで保存する。
- **利用元**: `cogs/admin.py` / `cogs/antiraid.py`。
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

- **機能概要**: サーバー構成スナップショット（チャンネル・ロール・権限の JSON）を保存・取得する。Discord オブジェクトからペイロードを組み立てるのは Cog 側の責務。
- **利用元**: `cogs/admin.py` / `cogs/setup.py` / Web。
- **扱うテーブル**: `backups`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await create_snapshot(db, *, guild_id, payload)` | スナップショットを保存し ID を返す |
| `await latest(db, guild_id)` | 最新のスナップショット |
| `await list_snapshots(db, guild_id, *, limit)` | 新しい順の一覧 |

---

## services/lockdown.py — 緊急ロックダウン

- **機能概要**: 緊急ロックダウンの復旧情報をギルド単位で保存する。チャンネル権限を変える前に「変更前の `@everyone` の `send_messages`」を保存し、解除時はその値だけを戻す。有効なロックダウンはギルドごとに 1 件。
- **利用元**: `cogs/antiraid.py` / Web。
- **扱うテーブル**: `lockdowns`。

### 公開関数

| 関数 | 説明 |
| --- | --- |
| `await begin(db, guild_id, previous)` | ロックダウンを開始（すでに有効なら `None`）。権限の取得〜変更を含めて排他するため、呼び出し側で `guild_lock()` を取ってから呼ぶ |
| `await get_active(db, guild_id)` | 有効なロックダウンを取得 |
| `await set_panel_message(db, guild_id, message_id)` | 解除パネルのメッセージ ID を記録 |
| `guild_lock(guild_id)` | そのギルドの開始・解除を排他する `asyncio.Lock`（解除は復元 → `finish()` まで保持） |
| `await finish(db, guild_id, *, remaining, started_at)` | 復元結果を保存（失敗分が残れば有効なまま保持）。`started_at` を渡すとその世代の行だけを更新し、古い解除が新しいロックダウンを消さない（更新できたら `True`） |

## 命名・衝突防止メモ

- テーブル名・カラム名は機能名で一意にする。スキーマ変更は `services/database.py` のモジュール変数 `MIGRATIONS` にバージョンを追記し、既存 DB の移行手順を PR に書く。
- 同じテーブルを複数のサービスから直接触らない。所有するサービスを 1 つ決め、他はそのサービス経由で読み書きする。
- `services/` に `discord` を import しない（Web ダッシュボードと共有するため）。`tests/test_structure.py` が機械的に検査する。
