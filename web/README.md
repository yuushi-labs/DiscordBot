# web/ — Web ダッシュボード

**Bot と同じ `data/` の SQLite（WAL）を、`services/` 経由で読み書きする管理画面です。**
`python main.py` で Bot と同時に起動し、単体でも `uvicorn web.app:create_app --factory` で起動できます。

> 状態: 実装済み（FastAPI / Jinja2 / Discord OAuth2 / 統計画面）。
> Bot を再起動しなくても、ダッシュボードからの設定変更は次のイベントでそのまま反映されます（同じ DB を共有しているため）。

## 起動方法

### 1. Bot と一緒に起動する（推奨）

```bash
python main.py
```

- `WEB_ENABLED=true`（既定）なら、Discord Bot と同じイベントループで `uvicorn` が並行起動します。
- 既定の待ち受けは `http://127.0.0.1:8080`（`WEB_HOST` / `WEB_PORT` で変更）。
- どちらかが異常終了すると、もう一方も止めてプロセスごと終了します（中途半端に片方だけ残さない）。
- Bot の状態（ギルド名・チャンネル・ロール・レイテンシ・稼働時間）は `services/bot_bridge.py` のスナップショットを 20 秒ごとに更新して参照します。
- Web は Bot の DB マイグレーション完了を待ってから同じ DB に接続します（初回起動時に 2 プロセスが同時に ALTER しないようにするため）。

### 2. ダッシュボードだけを起動する

```bash
uvicorn web.app:create_app --factory --host 127.0.0.1 --port 8080
```

DB のパスは `DB_PATH`（既定 `data/discordbot.db`）。`create_app` は環境変数から `WebSettings` を組み立てます。

## 環境変数

| 変数 | 既定 | 説明 |
| --- | --- | --- |
| `WEB_ENABLED` | `true` | `main.py` 起動時にダッシュボードも起動するか |
| `WEB_HOST` | `127.0.0.1` | 待ち受けアドレス。外部公開するならリバースプロキシの後ろに置く |
| `WEB_PORT` | `8080` | 待ち受けポート |
| `DISCORD_CLIENT_ID` | 空 | Discord OAuth2 のクライアント ID（公開値。招待 URL の組み立てと概要画面の「Bot を招待」ボタンにも使う） |
| `DISCORD_CLIENT_SECRET` | 空 | Discord OAuth2 のクライアントシークレット（画面・API には出さない） |
| `DISCORD_REDIRECT_URI` | 空 | 例: `http://127.0.0.1:8080/auth/callback`（Discord Developer Portal の Redirects に同じ値を登録） |
| `SESSION_SECRET` | 空 | セッション Cookie の署名鍵。未設定なら起動ごとにランダム生成（再起動でログアウト） |
| `DASHBOARD_DEV_TOKEN` | 空 | 開発用ログインのトークン。**空なら開発ログインは無効** |

## 認証（Discord OAuth2）

1. `/login` の「Discord でログイン」→ `/auth/login` が `state` を発行し、`https://discord.com/oauth2/authorize`（scope: `identify guilds`）へリダイレクト。
2. `/auth/callback` で `state`（Cookie と照合）を検証 → コードをトークンに交換 → `/users/@me` と `/users/@me/guilds` を取得。
3. `ADMINISTRATOR`（`0x8`）または `MANAGE_GUILD`（`0x20`）、またはオーナーのギルドだけをセッションに残す。
4. HMAC-SHA256 で署名した HttpOnly / SameSite=Lax の Cookie（12 時間）に保存する。改ざん・期限切れは無効。

### 開発用ログイン

`DASHBOARD_DEV_TOKEN` を**明示的に設定したときだけ** `/login` に「開発用ログイン」が出ます（既定は無効）。
ローカルで Client ID を用意する前の画面確認や CI 用です。本番の既定は完全な Discord OAuth2 です。

### 認可と CSRF

- どの画面・API も、URL の `guild_id` がセッションの操作可能ギルドに無ければ **403**。
- 未ログインの画面は `/login` へ **302**、API は **401**。
- 変更系（POST / PUT）はセッションごとの `csrf` トークンをフォーム（`csrf`）またはヘッダ（`X-CSRF-Token`）で要求する。API 利用時は `GET /api/me` の `csrf` を使う。
- 秘密情報（`DISCORD_TOKEN` / `DISCORD_CLIENT_SECRET` / `SESSION_SECRET`）は画面・API・テンプレートのどこにも出さない。

## 画面

| パス | 内容 |
| --- | --- |
| `/` | 概要。操作できるギルドごとに、7 日間の検知・誤検知解除・処罰・チケット・抽選・コマンド実行をカード表示。Bot の稼働状態・レイテンシ・稼働時間も表示。**Bot 未導入のギルドには「Bot をサーバーに招待する」ボタン**（`DISCORD_CLIENT_ID` から組み立てた OAuth2 招待 URL。管理者権限は要求しない） |
| `/guilds/{id}/settings` | 管理・荒らし対策設定。プリセット（ゆるめ / 標準 / 厳格）、ドライラン、ログチャンネル、隔離ロール、管理者/Mod ロール、除外ロール、Heat のしきい値・配点・減衰。保存前に確認ダイアログ、保存後は監査ログに記録 |
| `/guilds/{id}/welcome` | 入退室メッセージ・Embed タイトル/カラー・自動ロール。入力に合わせて Discord 風の**ライブプレビュー**を更新（サーバー側 `POST /api/guilds/{id}/welcome/preview` も同じ組み立てを使う） |
| `/guilds/{id}/analytics` | 統計。日別の検知（誤検知解除を重ねた棒グラフ）、処罰内訳、検知ルール、チケット（状態・担当者別）、便利機能の利用状況、よく使うコマンドと成功率、レイテンシ。期間は 7 / 14 / 30 / 90 日 |
| `/guilds/{id}/logs` | 検知ログ（**その場で「誤検知として解除」**、残留 Heat もリセット）、処罰履歴、チケット担当者別、ダッシュボードからの設定変更履歴 |

### 設定画面の UX（人気 Bot の口コミを踏まえた点）

- **ギルド切り替えチップは今開いているタブを保つ**（統計を見ているときに別サーバーへ移っても統計のまま。`/guilds/{id}/analytics` など）。
- **プリセットは説明つきのカード**で選ぶ（「標準は何が変わるか」がその場で分かる）。
- **ドライランを先に使う**導線を明記（Wick の「誤検知が怖い」「設定が複雑」という不満への対策）。
- **保存前の確認ダイアログ**と、**送信ボタンの二重押し防止**、**未保存のまま離脱しようとしたときの警告**。
- 入力はサーバー側でも Bot と同じ検証（Heat しきい値の昇順・非負など）を通し、**ダッシュボードが受け付けた値は Bot がそのまま使える**。
- スマホ幅ではカードが 1 列になり、表は横スクロール、操作ボタンは 42px 以上を確保。

### チケットの会話ログ（Transcript）について

チケットを閉じると Markdown の会話ログがログチャンネルへ添付されます。**個人間の相談や通報内容が含まれる**ため、ログチャンネルはスタッフだけが見られる権限にしてください（Ticket Tool のレビューでも最頻出の設定ミスとして挙げられています）。

## JSON API

認証は Cookie セッション。変更系は `GET /api/me` の `csrf` を `X-CSRF-Token` か JSON の `csrf` に付ける。

| メソッド | パス | 内容 |
| --- | --- | --- |
| GET | `/api/me` | ログインユーザー・操作可能ギルド・`csrf` |
| GET | `/api/status` | Bot の `ready` / `latency_ms` / `uptime_seconds` / ギルド数 |
| GET | `/api/guilds` | 操作可能ギルド（Bot 導入済みかのフラグ付き） |
| GET | `/api/guilds/{id}/settings` | 現在の設定 |
| PUT | `/api/guilds/{id}/settings` | 設定の部分更新（`preset` / `dry_run` / `log_channel_id` / `quarantine_role_id` / `admin_role_ids` / `exempt_role_ids` / `thresholds` / `weights` / `decay_per_minute`） |
| GET | `/api/guilds/{id}/welcome` | ウェルカム設定 |
| PUT | `/api/guilds/{id}/welcome` | ウェルカム設定の更新 |
| POST | `/api/guilds/{id}/welcome/preview` | メッセージをサンプルユーザーで展開したプレビュー |
| GET | `/api/guilds/{id}/analytics?days=30` | 統計（検知・処罰・チケット・利用状況・コマンド・Bot 状態） |
| POST | `/api/guilds/{id}/detections/{detection_id}/release` | 誤検知として解除（2 回目は 409） |
| GET | `/api/guilds/{id}/audit-logs` | 設定変更の監査ログ |

## 構成

```
web/
├── app.py            # FastAPI アプリ（create_app / ルート / 認証・認可 / CSRF）
├── auth.py           # Discord OAuth2 クライアント・署名付きセッション
├── config.py         # WebSettings（環境変数・Settings からの変換）
├── templates/        # base / login / overview / settings / welcome / analytics / logs
├── static/           # style.css（レスポンシブ）/ app.js（確認・未保存警告・ライブプレビュー）
└── README.md
```

- DB は `services/Database` を lifespan で開き、Bot とは別接続（WAL）で共有する。
- 集計は `services/analytics.py`、監査は `services/dashboard.py`、設定は `services/guild_settings.py` / `services/welcome.py` を呼ぶ。**Web 側に SQL を書かない**。
- `services/` に `discord` を持ち込まない規約は維持している（Bot の状態は `services/bot_bridge.py` の dict 経由）。

## テスト

```bash
python -m pytest tests/test_web.py -q
```

OAuth2 のクライアントは `create_app(oauth_client=...)` で差し替え可能。テストでは次を確認している。

- 未認証の画面 302 / API 401
- OAuth2 のログイン → セッション Cookie → 操作可能ギルドだけが残る
- ギルド切り替えチップが現在のタブ（設定 / ウェルカム / 統計 / ログ）を保つ
- Bot 未導入ギルドの招待 URL（Client ID・ギルド指定・管理者権限を要求しないこと）
- 権限のないギルドは 403
- CSRF なしの更新は 403、ありは成功して監査ログに残る
- しきい値の順序違反は 400
- ウェルカムのプレビュー展開
- 統計 API の件数（検知・チケット・コマンド成功率）
- 誤検知解除と 2 回目の 409
- 開発用ログインが既定で無効 / 明示時だけ有効
- `WEB_ENABLED` の既定 true、`main.py` の同時起動設定

## 本番運用の注意

- `127.0.0.1` のまま、SSH トンネルかリバースプロキシ（HTTPS）経由で開く。直接インターネットへ公開しない。
- `SESSION_SECRET` を設定してセッションを再起動後も維持する。
- Discord Developer Portal の OAuth2 → Redirects に `DISCORD_REDIRECT_URI` と完全一致する URL を登録する。
- ログチャンネル（Transcript の送信先）はスタッフ限定にする。
- DB のバックアップは `services/database.backup_to()`（`VACUUM INTO`）を使う。
