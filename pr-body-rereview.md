## 変更内容

Muse の再レビュー報告（`discordbot-review-report-20261210-v2.md`）の中1〜中8と、前回修正で生じた回帰2件（中2・中3）を修正する。

### 中1: トークン復号失敗／欠落の fail-open を解消（`web/app.py`）
- `current_session()` で、開発ログ以外のセッションに `access_token` が無い（復号失敗・OAuth 前の壊れた行）場合はセッションを削除して無効化（画面は `/login` へ、API は 401）。
- `current_guilds()` も `session.dev` 以外でトークンが無ければ 403。保存済みギルド一覧での認可をやめる。

### 中2（回帰）: purge 確認ボタンの引数順（`cogs/admin.py`）
- `channel_usable_problem(interaction.user, channel, ...)` → `(channel, member)` に修正。呼び出しを `_purge_channel_problem(channel, member)` にまとめ、引数順をテストで固定した。

### 中3（回帰）: transaction 内デッドロック（`services/database.py`）
- `pragma()` / `schema_version()` / `backup_to()` は、トランザクション内から呼ばれたらロック待ちにせず即 `RuntimeError`。
- トランザクション所有者を `ContextVar` で子タスクにも伝播。親のトランザクション中に子タスクから `transaction()` / `write()` を呼んでも即エラー。

### 中4: 危険権限リストの漏れ（`services/tuning.py` / `services/role_validation.py`）
- `manage_messages` / `manage_nicknames` / `move_members` / `mute_members` / `deafen_members` / `view_audit_log` / `create_instant_invite` / `manage_expressions` / `manage_events` を追加。
- `PERMISSION_BITS` も同名を網羅（テストで一致を検査）。設定時（Web / setup / ロールパネル / welcome）と付与直前（パネルの押下・参加時の自動付与・隔離）の両方で拒否。

### 中5: Web HTML 経路の welcome / quarantine（`web/app.py`）
- HTML の welcome 保存も、自動付与ロールの変更・「自動付与を有効にする」操作は `ADMINISTRATOR` のみ（API と同条件）。有効化時は保存済み自動ロールも再検証。
- 設定画面・API とも、隔離ロールの変更は `ADMINISTRATOR` のみ（未使用だった `quarantine_changed()` を適用）。

### 中6: admin/exempt と付与ロールの重なり（`services/role_conflicts.py` 新規ほか）
- 管理者/Mod・除外・隔離と、自動付与（welcome）・ロールパネルのロールが同じロールを指す設定は保存時に拒否（`guild_settings` / `welcome` / `rolepanel` の各サービス）。
- 付与直前にも再検証し、管理者/Mod・除外・隔離ロールはパネル・自動付与から配らない（`cogs/ui.reserved_role_problem`）。隔離ロールが重なっている場合はタイムアウトで代用。

### 中7: `/warn` の階層チェック（`cogs/admin.py`）
- timeout / kick / ban と同じく、対象が実行者以上・Bot 以上・自分自身のときは警告を記録しない（`enforced_actions` 経由の BAN 前提を満たさせない）。

### 中8: setup の参照用ロールで managed を拒否（`cogs/setup.py`）
- 参照用（管理者/Mod・除外）でも `managed` ロールを拒否し、Web と統一。
- 危険権限の扱いは「参照用ロールは Bot が付与しないため許可」に統一（Web 側も同様に変更）。正当な `administrator` ロールを免除対象にできるようになり、過剰ブロックも解消。

### 低〜中9/10: スナップショットの fail-closed・`@everyone`
- `permissions` / `managed` / `is_default` の欠落、`position`・`permissions` の型不正、`bot_top_role_position` 不明は設定を拒否（fail-closed）。
- `@everyone` を管理者/除外ロールに入れても、モデレーター判定・免除判定では無視（`GuildSettings.admin_role_set` / `exempt_role_set`）。

## 追加・削除したコマンド
なし（挙動・権限の変更のみ）。

## README / SPEC の更新
- `SPEC.md` 9.2（warn の階層）・9.5 Step 3（参照用ロールと重なりの禁止）・9.8（Web のセッション無効化・ロール設定の権限）・12 章（決定履歴 2026-12-11）。
- `cogs/README.md`（rolepanel / welcome / warn / setup の検証内容）。
- `services/README.md`（`services/role_conflicts.py` 追加、`role_validation`・`tuning`・`guild_settings`・`rolepanel`・`welcome`・`database` の説明更新）。

## 動作確認
- `python -m pytest -q` → **390 passed**（既存 348 + 追加 42、`tests/test_rereview_v2.py`）
- `python -m ruff check .` → All checks passed
- `python -m ruff format --check .` → 97 files already formatted

## 追加した回帰テスト（`tests/test_rereview_v2.py`）
- purge 確認の引数順、transaction 内 pragma/schema_version/backup_to と子タスクの即エラー
- 危険権限の全項目検出（Bot / Web）、壊れたスナップショットの拒否、`bot_top` 不明
- 参照用ロールの managed 拒否・危険権限許可、重なりの拒否（設定 / welcome / パネル / setup 下書き）
- `@everyone` の admin/exempt、付与直前の再検証（welcome 参加時・パネル押下・隔離）
- Web: トークン無しセッションの拒否（画面・API）、HTML welcome / quarantine の管理者限定、既存自動ロールの有効化
- `/warn` の階層（上位者・自分自身）
