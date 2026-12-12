## 🎛️ Web ダッシュボード第 2 弾: ロールパネル・チケットの Web 化と UI 総点検

「コマンドでできることはダッシュボードでもできるように」という方針に沿って、**ロールパネル**と**チケット**の確認・設定を Web に追加し、ナビゲーションと表示を点検しました。Jev AI の設定画面（opt-in・AI 専用ドライラン・除外チャンネル・当サイクルの使用額/予算上限）はすでに Web に実装済みだったため、今回は仕様（SPEC 9.11・9.18）どおりか確認する対象としています。

### 追加した画面

| パス | 内容 |
| --- | --- |
| `GET /guilds/{id}/rolepanel` | 登録済みパネルの **専用ID・タイトル・投稿先行・メッセージID・選択モード・ロール数・状態**（削除されたロール／`@everyone`／`managed`／危険な権限／チャンネル上書き／Bot より上位／投稿先の消失）を一覧。タイトル・説明文・モード・配布ロールの編集と、登録の削除 |
| `POST /guilds/{id}/rolepanel/{panel_id}` | パネルの保存（`services/rolepanel.update_panel()`。ロールを変えない編集は `expect_role_ids` で同時編集を検知） |
| `POST /guilds/{id}/rolepanel/{panel_id}/delete` | 登録の削除（Discord のメッセージは消さず、その旨を画面に明記） |
| `GET /guilds/{id}/tickets` | ログの保存先（ギルド設定の `log_channel_id`）と、設置済みパネルのタイトル/説明文/サポートロール・連番・対応中件数 |
| `POST /guilds/{id}/tickets/log-channel` | ログの保存先の変更（`log_channel_checked_against` で同時変更を検知） |
| `POST /guilds/{id}/tickets/{message_id}` | チケットパネルのタイトル・説明文・サポートロールの保存 |

### 安全条件（既存ルールを踏襲）

- **検証は Bot と同じ基準をサービス層で共有**（Web 側に判定を書き直さない）
  - 配布ロール: `services/role_validation.grant_role_problem()`（`cogs/ui.role_assign_problem()` と同じ `@everyone`・`managed`・危険な権限・チャンネル権限の上書き・Bot 階層）。予約ロール（管理者/Mod・除外・隔離）との重なりは `services/role_conflicts` が保存時に拒否
  - ログの保存先: `services/role_validation.private_log_channel_problem()`（`cogs/ui.private_log_channel_problem()` と同じ規則。`@everyone` 閲覧可・**閲覧権限を確認できない**・テキスト以外・存在しないチャンネルは拒否＝fail-closed）
  - サポートロール: `services/tickets.evaluate_support_roles()` を再利用（`@everyone`・`managed`・`administrator`・存在しないロールは拒否、強い権限は警告）。文面は `services/tickets.describe_support_role()` に集約し、Cog と共有
- **権限**: パネルのタイトル等は `ADMINISTRATOR` または「サーバー管理」＋「ロールの管理」。**配布ロールの変更は `ADMINISTRATOR` のみ**（OAuth のギルド一覧からは実行者のロール階層を検証できないため、隔離・自動付与ロールと同じ扱い）。チケットパネルの編集は Bot の `_can_manage_tickets()` と同じ（`ADMINISTRATOR` または「チャンネルを管理」）
- **書き込みルートはすべて CSRF 検証＋`write_guild_access()` の再照会**（読み取りの 60 秒キャッシュを使わない）。`tests/test_manus_security.py` の AST ルート検査の対象に自動で入る
- **監査ログは書き込みと同じトランザクション**（`rolepanel.update` / `rolepanel.delete` / `ticket.update` / `ticket.log_channel`。操作者・IP・変更前後）
- 別ギルドのパネルは `guild_id` を必ず照合して取得（一覧・編集・削除とも不可）
- 入力は `_require_int_list`（snowflake 範囲）・`clean_title` / `clean_description` / `validate_mode` / `clean_title`（チケット）で検証

### UI 総点検

- タブに **🎭 ロールパネル**・**🎫 チケット** を追加（サーバー切り替えでも今のタブを保つ。スマホ幅はタブが横スクロール）
- 未定義だった `.alert-info`（設定画面の AI 告知で使用）を CSS に追加（ダークでも `--surface-2`/`--ink` で読める）
- Bot 未接続・チャンネル消失・危険なロールを「何が起きているか／どうすればよいか」で表示。Discord 上の見た目の更新方法（ロールパネルは「表示を更新」/`/rolepanel repost`、チケットは `/ticket edit` の保存/`/ticket panel` の再設置）を画面に明記

### 追加・更新したファイル

- `web/app.py`（6 ルート）、`web/templates/rolepanel.html`・`web/templates/tickets.html`（新規）、`web/templates/base.html`、`web/static/style.css`
- `services/role_validation.py`（`grant_role_problem(s)` / `private_log_channel_problem` / `can_manage_tickets`）、`services/rolepanel.py`（`update_panel` / `delete_panel` に同じトランザクションの `audit`）、`services/tickets.py`（`describe_support_role` / `support_role_problems_from_snapshot` / `update_panel` の `audit`）
- `cogs/tickets.py` は判定文面の呼び出しだけを 1 行に置き換え（挙動は不変・コマンド変更なし）
- `SPEC.md`（9.18 追加・9.8 更新・決定履歴）、`web/README.md`、`services/README.md`

### 動作確認（実測）

- `ruff check .` / `ruff format --check .` パス
- `pytest`（`TMPDIR` をワークスペース配下にして分割実行）**1418 テスト**すべてパス（うち今回追加 38 件）
  - 新規 `tests/test_web_rolepanel_tickets.py`: 一覧・編集・削除・監査ログ、配布ロールの拒否（`administrator`・`@everyone`・`managed`・Bot より上位・存在しない・空）、管理者以外のロール変更拒否、スナップショットなしの fail-closed、CSRF、権限剥奪後の再照会（403）、別ギルドのパネル不介入、ログ保存先の拒否（公開・音声・権限不明・存在しない）、サポートロールの拒否（`administrator`・`@everyone`・`managed`・存在しない・10 個超）と強い権限の警告、同時編集
- 既存テスト（`test_manus_security.py` の AST ルート検査、`test_rolepanel*`、`test_ticket*`、`test_web.py` など）もパス

### 補足

- PR #37（全体バグ探索・監査の修正）が先に main へ入ったため、取り込んで競合（`SPEC.md` の決定履歴）を解消済みです。PR #35（機能設定タブ）が先にマージされた場合は、同じく `main` を取り込み、`🧩 機能設定` のタブ構造に統合します。
