## 概要

他 Bot 比較研究（2026-12-24）の **Step 2-⑨: 招待トラッカー（誰の招待で参加したか・招待者ランキング）** を実装しました。

誰の招待コードで誰が参加したかを記録し、招待者ランキングと Fake・退出を集計します。**ギルド単位の opt-in（既定 OFF）**で、OFF のギルドでは `guild.invites()` の取得も DB への保存もしません。招待の帰属は**推測しません**（特定できない参加は理由付きの `unknown` として安全に記録します）。

> 並行作業の注意: 別ブランチの Step 2-⑦ も v39 で採番している可能性があります。先にマージされた方が v39 を取り、後続は rebase して採番し直します（本ブランチは **v39・76 テーブル** で作成）。

## 変更内容

### スキーマ v39（テーブル数 73 → 76）

- `invite_tracker_settings`: ギルドごとの設定（`enabled` 既定 0・`log_channel_id`（任意）・`fake_days`（既定 1・1〜30）・`new_account_days`（既定 7・0〜90、0 で無効）・`revision`・`updated_at` / `updated_by`）
- `invite_cache`: 招待コードごとの最後の `uses` と招待者・種類（`temporary` / `max_uses` / `max_age` / `channel_id` / `created_at`）。`(guild_id, code)` が主キー
- `invite_uses`: 参加 1 件ごとの記録（参加者・招待コード・招待者・`resolution`（`invite` / `vanity` / `unknown`）・`resolution_detail`・`new_account`・`state`（`regular` / `left` / `fake`）・`joined_at` / `left_at`）。`joined_at`・`user_id`・`inviter_id` に索引

### 招待追跡ロジック（フェイルセーフ徹底）

- **キャッシュ更新**: 有効化時（コマンドの `refresh_cache()` / Web は `main.web_action` の `invites.refresh_cache`）・`on_ready`（ON のギルドだけ）・`on_guild_join`・`on_invite_create` / `on_invite_delete`。OFF のギルドでは何もしません
- **参加時の帰属**: `on_member_join` で最新の `guild.invites()` とキャッシュの `uses` を比較し、**差分が 1 件だけ**のときにその招待コード・招待者へ帰属（`invite`）。バニティ URL の使用数が増えたときだけ招待者なしの `vanity`
- **推測で帰属させない（`unknown` + 理由）**

| 状況 | `resolution_detail` |
| --- | --- |
| Bot に `manage_guild` 権限がない（`guild.invites()` を呼ばない） | `no_manage_guild` |
| HTTP 429（レート制限） | `rate_limited` |
| その他の取得失敗 | `fetch_failed` |
| キャッシュが空（有効化直後など） | `cache_miss` |
| 複数の招待で使用数が増えた | `ambiguous` |
| どの招待の使用数も増えていない | `no_delta` |
| 一時招待などが消えた | `invite_gone` |
| 招待コードは分かるが招待者が分からない | `inviter_unknown` |

- キャッシュに無い新しい招待は候補にしません。取得に失敗した参加ではキャッシュを消しません（次の参加で差分を取れるようにする）
- **退出・Fake・新規アカウント**: `on_member_remove` で直近の在籍記録を 1 件だけ更新。参加から `fake_days` 日未満なら `fake`、それ以外は `left`（壊れた参加時刻は `left`）。アカウント作成から `new_account_days` 未満は `new_account=1` の参考指標（ランキングの合否には使わない）。Bot は記録しない
- **ログ通知（ウェルカムとは独立）**: `log_channel_id` 設定時だけ、参加・退出を Embed で送信。宛先は送信の直前に `private_log_channel_problem()` で確認し、**非公開テキストチャンネル以外・Bot の権限不足・送信エラーは送らない**（記録は残す）。送信はすべて `AllowedMentions.none()`、利用者由来の文字列はエスケープ

### 追加・変更したコマンド（すべてハイブリッド `/`・`.!`）

| コマンド | 権限 | 説明 |
| --- | --- | --- |
| `/invites`（引数なし） | `manage_guild` | 設定と集計を表示 |
| `/invites status` | `manage_guild` | 設定と集計（記録件数・帰属の内訳・在籍/退出/Fake・新規アカウントの参考）を表示 |
| `/invites toggle [on\|off]` | `manage_guild` | ON/OFF。ON にすると現在の招待一覧でキャッシュを用意する（できなければ警告し、次の参加は unknown） |
| `/invites settings [log_channel] [clear_log_channel] [fake_days] [new_account_days]` | `manage_guild` | 設定の表示・変更（ログ通知は非公開テキストのみ・Fake 1〜30 日・新規アカウント 0〜90 日） |
| `/invites who <member>` | 全員 | 指定メンバーの最新の参加記録（招待コード・招待者・判定の理由・状態） |
| `/invites leaderboard` | 全員 | 招待者ランキング（在籍が多い順・上位 10 人） |
| `/invites reset` | `manage_guild` | 確認 Embed＋永続 Button で招待履歴をリセット（押すまで削除しない） |

- 永続 View: `InvitesResetView`（`invites:reset:confirm` / `invites:reset:cancel`。`cog_load()` で `bot.add_view()` 登録、押下のたびに `manage_guild` を再検証し `view_state.claim()` で 1 回だけ実行）
- `/help` の「📊 情報・統計」ジャンルに `Invites` を追加

### Web ダッシュボード

- 新画面 **`/guilds/{id}/invites`**（機能設定タブ・索引 `/features` の「エンゲージメント」に追加）
  - ON/OFF・ログ通知チャンネル（非公開テキストのみ・未設定可）・Fake 判定日数（1〜30 日）・新規アカウントの参考日数（0〜90 日）
  - 集計（記録・招待コード特定・バニティ・特定できない・在籍/退出/Fake・新規アカウント）、招待者ランキング（上位 20 人）、最近の参加記録（最大 20 件。判定の理由・状態・参考を表示）
  - **招待履歴のリセット**（確認ダイアログ付き。`invite_uses` だけを削除し、招待キャッシュと設定は残す）
  - 権限は `/invites` と同じ **`MANAGE_GUILD`（または管理者）**。CSRF・`write_guild_access()`・`revision` 楽観ロック付き
  - ログ通知チャンネルは Bot 起動中は `channel.check_private` で Discord から取り直して確認（Bot 未起動時はスナップショットで `private_log_channel_problem()` と同じ規則により fail-closed）
  - 有効化（OFF→ON）のときは `invites.refresh_cache` で Bot 側の招待キャッシュを用意する（Bot 未起動なら保存は成功し、起動後に作られる）
- `web/templates/invites.html` を追加、`base.html` の機能ページ一覧・`_feature_tabs.html`・`web/routes/features.py`・`web/helpers.py`（`INVITE_LABELS`）を更新

### 監査ログ

- 詳細監査ログ: `invite_admin_action`（設定変更・ON/OFF・リセット。`cogs/logging.py` に表示を追加）
- Web の変更は `dashboard_audit_logs`（`invites.update` / `invites.reset`）にも記録

## ドキュメント同期

- `SPEC.md`（9.31 第 27 弾・9.8 機能設定・第 2 章・11.2 #5・決定履歴）
- `README.md`（スキーマ表記）・`cogs/README.md`（一覧表・Cog 詳細・コマンド表・永続 View）・`services/README.md`（サービス一覧・テーブル対応・詳細・スキーマ v39）・`web/README.md`（画面・機能設定・構成・テスト）

## テスト・確認

- 追加: `tests/test_invites.py`（26 件）— スキーマ v38→v39 移行、検証、`detect_used_invite()` の全分岐（cache_miss / invite / vanity / ambiguous / no_delta / invite_gone / inviter_unknown / 新規招待は候補にしない）、設定・revision、キャッシュ、参加・退出（Fake / left / 無効ギルド）、ランキング・集計・リセット、Cog のイベント（OFF では何もしない・ログ通知は非公開チャンネルのみ・429/403/500）、`on_ready` / `on_guild_join` / 招待作成・削除イベント、`/invites` の各コマンド
- 追加: `tests/test_web_invites.py`（10 件）— 画面表示、CSRF/権限/`MANAGE_GUILD`、保存・revision・監査（`dashboard_audit_logs` と詳細監査ログ）、ログ通知チャンネルの拒否（公開・一覧に無い ID）、Bot 起動中のライブ確認と `invites.refresh_cache`、履歴リセット
- `tests/test_database.py`（v39・76 テーブル・新テーブルの列）、`tests/conftest.py`（`cogs.invites`）、`tests/test_web.py` / `test_web_a11y.py` / `test_web_features.py`（画面一覧・権限なし 403）を更新
- ローカル実行: `ruff check .`・`ruff format --check .`・`mypy`（235 ファイル）すべて成功
- ローカル実行したテスト（すべて成功）: `test_invites.py` / `test_web_invites.py` / `test_structure.py` / `test_doc_sync.py` / `test_database.py` / `test_help.py` / `test_cog_logging_events.py` / `test_main_web_action_antiraid.py` / `test_web_request_guards.py` / `test_cogs_embed_and_mention_invariants.py` / `test_web.py` / `test_web_a11y.py` / `test_web_features.py` / `test_manus_security.py` / `test_security_audit.py` / `test_web_counters.py` / `test_web_sticky_roles.py`

## 未確認の注意点

- **Discord 実機での参加・退出フローは未確認**です（テストは Cog のリスナーを直接呼ぶユニットテスト）。実機では Bot の `manage_guild` 権限と Members Intent が必要です
- 参加が連続した場合、`uses` の差分が同じ招待 1 件にまとめて出ると最初の 1 人だけが `invite`、続く参加はキャッシュ更新済みのため `no_delta`（unknown）になります（推測で二重に帰属させないための仕様）
- 招待の帰属は `uses` の差分に依存するため、**有効化（およびキャッシュ作成）より前の参加や、Bot 停止中の参加**は unknown として記録されます。また、バニティ URL の使用数が招待一覧に現れず差分が取れない場合は `no_delta`（unknown）になります
