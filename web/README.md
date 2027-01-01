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
| `WEB_PUBLIC_URL` | 空 | リバースプロキシ配下の公開 URL（例: `https://bot.tkit.fyi`）。Cookie の `Secure` 判定と `/dashboard` の案内に使う。未設定なら `DISCORD_REDIRECT_URI` のオリジンを使う |
| `WEB_FORWARDED_ALLOW_IPS` | `127.0.0.1,::1` | `X-Forwarded-*` を信頼する接続元（uvicorn の `forwarded_allow_ips`）。Cloudflare Tunnel は `::1` から来ることがある |
| `SESSION_SECRET` | 空 | セッション Cookie（`session_id`）の署名鍵と、保存するアクセストークンの暗号鍵の導出元。未設定でも、一度だけ生成した鍵を DB と同じディレクトリの `.session_secret`（既定 `data/.session_secret`・`0600`。旧 `app_meta` の鍵は移行）に保存して再起動後もログインを維持する（ファイルを書き込めない環境では `app_meta` に保存するフォールバックがあり、その場合だけ鍵が DB に含まれる。明示設定を推奨。変更すると全セッションが無効になり再ログインが必要） |
| `DASHBOARD_DEV_TOKEN` | 空 | 開発用ログインのトークン。**空なら開発ログインは無効** |

### 表示テーマ（ダークモード）

- 右上のセレクト（ログイン画面はカード右下）で **「端末に合わせる」／「ダーク」／「ライト」** を選べる。未選択（端末に合わせる）では OS の `prefers-color-scheme` にそのまま追従し、端末側の切り替えにも即座に反応する。
- 選んだテーマは `localStorage`（`moriq-theme`。旧キー `pickle-theme` から自動移行）に保存し、`<head>` の小さなスクリプトで描画前に適用するので白いフラッシュが出ない。`<meta name="theme-color">` も現在の背景色に合わせて更新する。
- 配色は `web/static/style.css` の CSS 変数（`--bg` / `--surface` / `--ink` / `--on-accent` / `--alert-*-bg` など）に集約している。**直書きの色を足さない**こと（ダークで白浮き・視認性低下の原因になる）。
- CSS / JS は内容ハッシュ付き（`/static/style.css?v=<12桁>`）で読み込む。静的ファイルは `max-age` 付きで配信されるため、内容を変えたときに古い CSS がブラウザや CDN に残らないようにしている（`web.app.asset_version()`）。

## 認証（Discord OAuth2）

1. `/login` の「Discord でログイン」→ `/auth/login` が `state` を発行し、`https://discord.com/oauth2/authorize`（scope: `identify guilds`）へリダイレクト。
2. `/auth/callback` で `state`（Cookie と照合）を検証 → コードをトークンに交換 → `/users/@me` と `/users/@me/guilds` を取得。
3. `ADMINISTRATOR`（`0x8`）または `MANAGE_GUILD`（`0x20`）、またはオーナーのギルドだけをセッションに残す。
4. **セッション本体は SQLite の `web_sessions`**（`services/sessions.py`）に保存し、ブラウザには `s2.<session_id>.<HMAC-SHA256>`（約 90 バイト）の HttpOnly / SameSite=Lax の Cookie（12 時間）だけを持たせる。Cookie 名は `moriq_dashboard` / `moriq_oauth_state`。旧名 `pickle_dashboard` / `pickle_oauth_state` は読み取りだけ受け付け、次のログインで新しい名前に移行する。改ざん・期限切れ・旧形式は無効。
   - ログイン前の戻り先（`?next=`）は Cookie にユーザー入力を入れない（CodeQL `py/cookie-injection` / #190 対応）。サーバー側の短時間ストア（10 分・プロセス内・上限 1024 件）に検証済みの相対パスだけを保存し、Cookie `moriq_login_next_v2` には `n2.<token>.<HMAC-SHA256>` の署名付きランダムトークンだけを HttpOnly / SameSite=Lax で預ける。コールバックで検証し、使い捨てる（ストアに無い・改ざん・期限切れは `/` へ戻す）。
5. ログインユーザーが **管理サーバーを 200 件持っていても Cookie のサイズは変わらない**（以前の「セッションを Cookie に詰める」方式では 4KB を超えてブラウザに捨てられ、承認後 `/login` へ戻されていた）。
6. `/auth/logout` は Cookie を消すだけでなく、DB のセッション行も削除する。期限切れセッションは起動時とログイン時に掃除する。
7. ログイン後に参加サーバーが増減したら、権限確認（読み取りは 60 秒キャッシュ）のタイミングでセッションのギルド一覧も更新する（再ログイン不要）。**状態を変える操作（`POST` / `PUT` / `PATCH` / `DELETE`）はキャッシュを使わず、毎回 Discord へ問い合わせ直す**（権限を剥奪された直後に設定を変えられないようにする。問い合わせに失敗したらキャッシュを捨てる）。

### リバースプロキシ配下でのログイン（Cookie の扱い）

Cloudflare Tunnel など HTTPS 終端が前段にある構成で「承認後に `/login` へ戻される」状態を避けるため、次の方針にしている。

- **`X-Forwarded-Proto` を信頼する**: `main.py` は uvicorn に `proxy_headers=True` と `forwarded_allow_ips`（既定 `127.0.0.1,::1`）を渡す。これで `request.url.scheme` が実際の公開スキームになる。
- **`Secure` は公開 URL 基準**: `WEB_PUBLIC_URL`（無ければ `DISCORD_REDIRECT_URI` のオリジン）が https なら、リクエストのスキームに関係なく Cookie に `Secure` を付ける。
- **state Cookie は https で `SameSite=None; Secure`**: Discord から戻る遷移で確実に送られるようにする（http のローカル確認では `Lax`）。セッション Cookie は `SameSite=Lax`。
- **失敗理由を分けて返す**: コールバックは `/login?error=...` で理由を返し、`journalctl` にも `host` / `scheme` / `x-forwarded-proto` / state Cookie の有無を残す。`state_missing`（Cookie が届かない）/ `state_mismatch`（不一致）/ `token_exchange`（コード交換失敗。Redirects の不一致が多い）/ `discord_profile`（ユーザー・ギルド取得失敗）。
- **Cookie サイズは固定**: セッションを Cookie に詰めないため、ギルド数に関係なく約 90 バイト。OAuth 承認後 `/login` へ戻る原因（Cookie 4KB 超過）はこの方式で解消した。

### 開発用ログイン

`DASHBOARD_DEV_TOKEN` を**明示的に設定したときだけ** `/login` に「開発用ログイン」が出ます（既定は無効）。
ローカルで Client ID を用意する前の画面確認や CI 用です。本番の既定は完全な Discord OAuth2 です。

### 認可と CSRF

- どの画面・API も、URL の `guild_id` がセッションの操作可能ギルドに無ければ **403**。
- 未ログインの画面は `/login` へ **302**、API は **401**。
- 変更系（POST / PUT）はセッションごとの `csrf` トークンをフォーム（`csrf`）またはヘッダ（`X-CSRF-Token`）で要求する。API 利用時は `GET /api/me` の `csrf` を使う。
- 秘密情報（`DISCORD_TOKEN` / `DISCORD_CLIENT_SECRET` / `SESSION_SECRET`）は画面・API・テンプレートのどこにも出さない。
- Discord のアクセストークンはセッション本体として `web_sessions` に保存する（ブラウザの Cookie には出さない）。DB ファイル（`data/`）は Git 管理外にし、OS のファイル権限で保護する。
- 画面内の 302 リダイレクトは `web.app._redirect()`（内部で `_safe_redirect_url()` が検証）を通し、同一サイト内の相対パス（`/` 始まり・`//` やバックスラッシュ・制御文字を含まない・`urlsplit` で scheme/netloc を持たない）だけを `Location` に載せる。不正な値は警告ログを残して既定の `/`（未ログインの案内は `/login`。`default` 自体も同じ基準で検証し、不正なら `/`）へフォールバックする（オープンリダイレクト対策）。外部の Discord 認可画面へ向ける `/auth/login` の 1 か所だけは対象外。

## 画面

| パス | 内容 |
| --- | --- |
| `/` | 概要。**サーバーアイコン付き**のカードで、名前検索と「導入済み / 未導入」フィルタ、設定・統計・ログへのクイック導線。7 日間の検知・処罰・対応中チケットの要約（くわしい数字は統計へ）、Bot の稼働状態・レイテンシ・稼働時間。**Bot 未導入のギルドには「Bot をサーバーに招待する」ボタン**（`DISCORD_CLIENT_ID` から組み立てた OAuth2 招待 URL。管理者権限は要求しない） |
| `/guilds/{id}/settings` | 管理・荒らし対策設定。**用語の説明（折りたたみ）**、厳しさ設定（ゆるめ / 標準 / 厳格）、お試し監視、ログチャンネル、隔離ロール、管理者・モデレーターロール／除外ロール（ロール一覧があれば複数選択、無ければ ID のカンマ区切り）、**一般コマンドの返信を実行者だけに表示**、**AI モデレーション（Jev AI）**（opt-in・AI のお試し監視・処置・除外チャンネル・当サイクルの使用額 `$x.xx / $4.70`・外部送信の告知。しきい値と加点は「詳細設定」に折りたたみ）、危険度のしきい値・配点・減衰（カードごと「詳細設定」に折りたたみ）。**未保存の変更を表示**し、保存前に確認ダイアログ、保存後は監査ログに記録。AI 設定の変更は管理者（`ADMINISTRATOR`）のみ |
| `/guilds/{id}/welcome` | 入退室メッセージ・カードのタイトル/色・自動ロール（ロール一覧があれば複数選択）。入力に合わせて Discord 風の**プレビュー**を更新（サーバー側 `POST /api/guilds/{id}/welcome/preview` も同じ組み立てを使う） |
| `/guilds/{id}/rolepanel` | ロールパネルの確認・編集。登録済みパネルの**専用ID・タイトル・投稿先チャンネル・操作方式（セレクト式／ボタン式）・ロール数・状態**（削除されたロール／Bot が付けられないロール／投稿先の消失）を一覧し、タイトル・説明文・選択モード（1 つだけ／複数）・操作方式（`select`/`button`・ボタン式は 20 個まで）・配布ロールを編集、登録を削除できる。`revision` は整数の世代（保存のたびに +1）。保存時は Bot と同じ基準（`@everyone`・`managed`・危険な権限・チャンネル権限の上書き・Bot の階層・予約ロールとの重なり）を通し、**配布ロールの変更は管理者（`ADMINISTRATOR`）のみ**（タイトル等は管理者 or 「サーバー管理」＋「ロールの管理」）。Discord 上の見た目はパネルの「表示を更新」ボタンか `/rolepanel repost` で更新される（削除は DB の登録だけを消し、メッセージは残る） |
| `/guilds/{id}/tickets` | チケットの確認・編集。**ログの保存先**（`@everyone` が閲覧できない非公開チャンネルのみ・確認できないチャンネルも拒否）、設置済みパネルのタイトル・説明文・**サポートロール**（`services/tickets.evaluate_support_roles()` と同じ基準：`@everyone`・`managed`・`administrator` は拒否、強い権限は警告）・**事前フォーム（作成前の質問・最大 5 問・`revision` 必須の楽観ロック）**を編集できる。**自動クローズ（無反応）**の ON/OFF・無反応とみなす時間・事前通知後の犹予時間も設定できる（既定 OFF・1〜720 時間にクランプ・`revision` 必須の楽観ロック）。**Web からの返信（スタッフ代理送信）**はギルド単位の opt-in（既定 OFF・`ticket_web_reply_settings`・`revision` 必須の楽観ロック）で、有効にすると**対応中のチケット一覧**（最近活動した順・最大 50 件）に返信フォームを出す（`POST /guilds/{id}/tickets/{ticket_id}/reply`。`manage_guild` または `can_manage_tickets`・CSRF・`write_guild_access()`・本文 1,800 文字クランプ・`AllowedMentions.none()`・連続送信のレート制限・送信直前の再検証は Bot の `ticket.web_reply`・監査ログには本文を残さずメタデータだけ）。対応中・担当済みの件数も表示。編集は管理者（`ADMINISTRATOR`）または「チャンネルを管理」権限（Bot のチケット Cog と同じ基準）。Discord 上のパネルの見た目は `/ticket edit`（保存）か `/ticket panel` の再設置で更新される |
| `/guilds/{id}/analytics` | 統計。期間は **7 / 30 / 90 日**のセグメントで切替。**誤検知解除率・コマンド成功率・チケット終了率の比率バー**、日別の検知（誤検知解除を重ねた棒グラフ）、処罰内訳、検知ルール、チケット（状態・担当者別）、便利機能の利用状況とよく使うコマンド（下部に折りたたみ）、レイテンシ |
| `/guilds/{id}/features` | **機能設定の索引**。21 画面を「モデレーションと安全」「エンゲージメント」「運用」に分けてカードで並べる（匿名目安箱を含む。サブタブの全画面と一致）。現在地のタブは「機能設定」のまま |
| `/guilds/{id}/antiraid` | **荒らし対策の状況と緊急ロックダウン**。緊急ロックダウンの状態・開始／解除ボタン（`POST /antiraid/panic`・`/antiraid/unpanic`、CSRF・権限確認・確認ダイアログ・監査ログ付き）、**パニック時の Discord 純正アクション（招待の一時停止・DM 制限）の opt-in 設定（ON/OFF・1〜24 時間）・Discord 側の状態・Moriq が設定した未解除項目の手動解除**（`POST /antiraid/incident-settings`・`/antiraid/incident-clear`、CSRF・`manage_guild`・確認ダイアログ・監査ログ付き）、参加ゲート・防衛レーダーの状態、許可済みの外部 Bot / Webhook、直近の `bot_guard` イベントを表示する。Bot 起動中は `/panic` と同じくチャンネル権限も止め、Web 単体のときはロックダウン状態を保存する |
| `/guilds/{id}/antiraid` | **荒らし対策の状況と緊急ロックダウン**。緊急ロックダウンの状態・開始／解除ボタン（`POST /antiraid/panic`・`/antiraid/unpanic`、CSRF・権限確認・確認ダイアログ・監査ログ付き）、**パニック時の Discord 純正アクション（招待の一時停止・DM 制限）の opt-in 設定（ON/OFF・1〜24 時間）・Discord 側の状態・Moriq が設定した未解除項目の手動解除**（`POST /antiraid/incident-settings`・`/antiraid/incident-clear`、CSRF・`manage_guild`・確認ダイアログ・監査ログ付き）、**Anti-Nuke 追加トリガーの検知・自動処罰（opt-in）設定**（`POST /antiraid/antinuke-settings`、CSRF・`administrator`・画面の `revision` 必須（古いフォームは `RevisionConflict` で拒否）・変更があるときだけ監査ログ付き。`manage_guild` だけの利用者にはフォームを `disabled` で表示し、保存も 403）、参加ゲート・防衛レーダーの状態、許可済みの外部 Bot / Webhook、直近の `bot_guard` イベントを表示する。Bot 起動中は `/panic` と同じくチャンネル権限も止め、Web 単体のときはロックダウン状態を保存する |
| `/guilds/{id}/setup` | **初期セットアップ（Web 版 `/setup`）**。まだ `/setup` を完了していないサーバーへ管理設定の上部と概要カードから案内する。厳しさ設定・お試し監視・ログチャンネル・管理者／除外ロール・隔離ロールを保存すると `guild_settings` に記録され、`setup_state` の保留理由を整理し、監査ログに `setup.complete` を残す |
| `/guilds/{id}/logs` | **キーワード検索（ルール・ユーザー ID・処置・理由・監査内容）と種別フィルタ（すべて / 検知 / 処罰 / 設定変更）**、検知ログ（**その場で「誤検知として解除」**、残っている危険度もリセット）、処罰履歴、ダッシュボードからの設定変更履歴（チケット担当者別は統計へ集約） |
| `/guilds/{id}/logging` | 詳細監査ログ。ON/OFF・**送信先（`private` が True の非公開テキストチャンネルだけを候補にし、保存の直前に再検証）**・本文の記録（既定 OFF）・保持日数（1〜30 日）・監視から除外するチャンネル（テキストとボイスを選べる）・**追加で記録するイベント種別（既定はすべて OFF。ボイス・スレッド／フォーラム・絵文字／スタンプ・招待・ニックネーム変更・予定イベントのチェックボックス。未知の種別は保存を拒否し、本文は記録しない。画面を開いたときの種別一覧を hidden で持ち、別の管理者が先に変えていたら上書きせず読み直しを促す）**。保存中のイベント件数を表示 |
| `/guilds/{id}/levels` | レベル・XP。ON/OFF・レベルアップ通知（チャンネル）・クールダウン（5〜3600 秒）・1 メッセージあたりの XP 範囲（1〜100）・XP 対象外チャンネル。**報酬ロールの一覧・追加・解除**（危険権限・チャンネル上書き・Bot 階層・`managed`・`@everyone`・予約ロールを保存の直前に再検証） |
| `/guilds/{id}/starboard` | スターボード。ON/OFF・転載先・絵文字・しきい値（1〜25）・**転載対象の許可/解除**（公開・非 NSFW・閲覧拒否者がいないことを保存の直前に再検証。転載先自身は許可できない） |
| `/guilds/{id}/sticky` | 固定メッセージ。ON/OFF・デバウンス（1〜60 秒）・再投稿間隔（10〜3600 秒）、チャンネルごとの**登録・本文の変更・一時停止/再開・解除**（折りたたみで 1 件ずつ編集）。**本文は管理者（`ADMINISTRATOR`）にだけ表示**（非公開チャンネルの内容を含み得るため） |
| `/guilds/{id}/filter` | NGワードフィルタ。単語・フレーズ・正規表現に一致する投稿を検知する設定（既定 OFF）。ON/OFF・一致したときの処置（削除のみ／削除＋Heat加算（段階的処置）／削除＋警告）・**除外ロール・除外チャンネル**（一覧があれば複数選択、無ければ ID のカンマ区切り）。**単語・フレーズの一括追加（1 行に 1 語・200 語まで）と削除、正規表現の追加（20 本・100 文字まで、後方参照や入れ子・隣り合う繰り返しは拒否）**、**判定テスト**（一致/不一致・正規化した本文・この設定での動作を表示。入力した文章は保存しない）。日本語の崩し書き（全角/半角・ゼロ幅文字・記号/空白挟み・長音・カナ）は正規化して照合し、コードブロック（閉じられていないものは末尾まで）・カスタム絵文字・メンションは対象外（インラインコードは逆引用符でのすり抜けを防ぐため判定）。全体ドライラン（管理設定）が ON の間は記録のみと画面に表示する。権限は Discord の `/filter` と同じ **`MANAGE_GUILD`（または管理者）**。変更は `revision` の楽観ロック・CSRF・`write_guild_access()` 付きで、`dashboard_audit_logs`（`filter.update` / `filter.words_add` / `filter.regex_add` / `filter.entry_remove`）と詳細監査ログ `ngword_admin_action` に記録する。**「🤖 Discord AutoMod 同期」カード**で、NGワードの単語・フレーズを Discord 純正 AutoMod の KEYWORD ルール（Bot が作成した専用ルールのみ）へ同期できる（opt-in・既定 OFF）。自動同期 ON/OFF（`POST /guilds/{id}/filter/automod`・`revision` 楽観ロック・競合は 409。ON にすると直ちに 1 回同期）、今すぐ同期（`POST /guilds/{id}/filter/automod/sync`）、管理ルールの削除（`POST /guilds/{id}/filter/automod/remove`）と、管理ルール ID・最終同期・同期済み/スキップ件数・スキップ理由と例・最後のエラーを表示する。Web からの同期・削除は `services/bot_bridge.py` の操作ランナー（`main.web_action` の `ngword.automod_sync` / `ngword.automod_remove`）経由で Bot の Cog を呼び、Bot 未起動時は理由を出して実行しない。自動同期が ON のときは単語の追加・削除・除外の変更・フィルタの ON/OFF の後に自動同期し、結果を保存後の画面に通知/警告で出す。監査は `dashboard_audit_logs` の `filter.automod_toggle` / `filter.automod_sync` / `filter.automod_remove` |
| `/guilds/{id}/roles` | 期限付きロール（`/role temp`）。期限付きロールの ON/OFF（既定 OFF）と最大期間（1〜365 日）、有効な期限付きロールの一覧（メンバー・ロール・期限・残り・付与した人）と**剥離に失敗したまま残っているもの**（失敗回数・理由）、各行の**「今すぐ終了」**（期限を「今」にして Bot の定期処理に剥離させる）。設定の保存と「今すぐ終了」は**管理者（`ADMINISTRATOR`）のみ**、`revision` の楽観ロック・CSRF・`write_guild_access()` 付き。有効化には Bot のスナップショット（鮮度 90 秒以内の準備完了）と Bot の `manage_roles` を要求する（権限が無くても画面は表示し、無効化はできる）。剥離に失敗したまま残っている行の「もう一度剥離する」で再試行できる。付与・取り消し・一覧は Discord の `/role temp add` / `remove` / `list`。変更は `dashboard_audit_logs`（`roles.settings` / `roles.expire`）と詳細監査ログ `temp_role_admin_action` に記録する |
| `/guilds/{id}/audit` | **権限監査（`/audit`）**。サーバーのロール・チャンネル権限の上書き・基本設定（検証レベル・露骨なコンテンツフィルタ・2FA 要件）・Bot の権限と階層を読み取り専用で診断し、**0〜100 点の安全度スコア・ランク（A〜D）・重大度（重大 / 注意 / 軽微）付きの改善提案（詳細・対処・減点）**を表示する。集計（ロール・チャンネル・管理者権限のロール数・人間の管理者メンバー数・管理者の Bot 数）と、Moriq の防御設定（お試し監視・管理ログチャンネル・隔離ロール・管理者/Mod ロール）の**減点しないヒント**も出す。**GET のみ（読み取り専用・POST は 405）**で、権限や設定を変更する操作は無い。閲覧は `guild_access()` と同じ `ADMINISTRATOR` / `MANAGE_GUILD` / オーナー。Bot のスナップショットが無い（起動していない・未参加）ときは理由を表示し、スナップショットが古い（90 秒超）ときとゲートウェイ切断中（`gateway_connected` が False）は警告を出す。管理者権限の実人数は Bot の実効 `ready` が True のときだけ操作ランナー（`main.web_action` の `perm_audit.member_counts`）で数え（オーナーも 1 人として数える。メンバー一覧が未取得なら `ok: false`）、取れないときは「—」と案内を出す。サービスは `services/perm_audit.py` |
| `/guilds/{id}/stickyroles` | スティッキーロール。退出→再参加時に許可されたロールを自動で復元する設定（既定 OFF）。ON/OFF・対象モード（`selected`＝指定したロールだけ／`all_safe`＝除外ロールを除く安全なロールすべて）・保持日数（1〜90 日）・**対象ロール・除外ロール**（ロール一覧があれば複数選択）。保存中件数と**復元できない対象ロールの警告**を表示する。対象ロールは保存の直前に Bot のスナップショットで再検証し（`@everyone`・`managed`・危険な権限・チャンネル権限の上書き・Bot の階層・予約ロールを拒否）、**変更は管理者（`ADMINISTRATOR`）のみ**。有効化（OFF→ON）には鮮度 90 秒以内の準備完了スナップショットと Bot の `manage_roles` を要求する。警告・エラーには非公開チャンネルの名前を出さない。`revision` の楽観ロック・CSRF・`write_guild_access()` 付き。Discord では `/stickyroles`（パネル・ON/OFF Button）で同じ設定を扱う |
| `/guilds/{id}/verify` | 認証パネル（Verify）。ON/OFF（明示 opt-in・既定 OFF）・投稿チャンネル・認証方式（`button`＝ワンクリックの**簡易ゲート**／`math`＝計算問題／`web`＝Web 認証（Discord ログイン＋確認ページ））・認証済みロール・未認証ロール（任意）・タイトル・説明。ロールの候補からは危険な権限・外部連携（`managed`）・Bot の最上位ロール以上・予約ロールと重なるものを外し、**保存時にもサーバー側で拒否**する。「パネルを送信 / 更新」は同じチャンネルなら同じメッセージを更新、「パネルを削除」は Bot がメッセージも消す（どちらも `bot_bridge` 経由。Bot 未起動時は理由を表示）。`@everyone` に非公開のチャンネルでの送信・削除は管理者（`ADMINISTRATOR`）だけ。保存は画面を開いたときの世代（hidden の `version`）と照合し、別の管理者が先に保存していたら上書きしない。未認証ロールの欄を空のまま保存したときは「変更しない」（保存済みのロールが候補から外れていても勝手に解除しない）。解除は「未認証ロールを使わない」を選ぶ。**認証待ち（Web 認証リクエスト）**の一覧（最大 50 件・表示名は Bot 未起動時は ID。表示するのは管理者または「サーバー管理」＋「ロールの管理」を持つ人だけで、それ以外には名前も ID も出さない）と、**一括承認**（`POST /guilds/{id}/verify/pending/approve`・管理者限定・CSRF・hidden の `expected_count` / `cutoff`（確認時点の最新発行時刻）と人数の楽観照合・Bot 起動中のみ・最大 25 人ずつ `verify.bulk_approve`）・**一括却下**（`POST /guilds/{id}/verify/pending/reject`・管理者限定・CSRF・同じ楽観照合・`cutoff` 以前のリンクを無効にするだけでロールは変えない。Bot 未起動時は DB を直接消す）。監査は `dashboard_audit_logs`（`verify.bulk_approve` / `verify.bulk_reject`）と詳細監査ログ（Bot 側で実行時） |
| `/guilds/{id}/tempvoice` | 自動ボイスチャンネル（Temp Voice）。ON/OFF（明示 opt-in・既定 OFF）・**ハブ VC**（入ると部屋ができるボイスチャンネル）・部屋を作るカテゴリ・コントロールパネルの投稿先（テキストチャンネル）・部屋名のテンプレート（`{user}` / `{username}`）・既定の人数制限（0〜99）・同時に作れる部屋の上限（1〜100）・**空室の自動削除**・**起動時の孤児掃除**。保存は画面を開いたときの世代（hidden の `version`）と照合し、ハブ VC・カテゴリ・投稿先は**保存の直前にスナップショットで種別を再検証**する（ボイスチャンネル・カテゴリ・テキストチャンネル以外は拒否）。いま生きている部屋（部屋名・部屋主・人数・人数制限・ロック/非表示）も一覧する。ハブ VC の候補からは自動で作った部屋を外し、保存時にも拒否する（片付けたときにハブごと消えるため）。投稿先を空にするときは、ハブ VC のカテゴリにテキストチャンネルがあるか確かめる（部屋主の名前は Bot のスナップショットの `voice_members` から引く。Bot 未接続時は ID 表示）。Bot の権限（`チャンネルを管理`・`メンバーを移動`・`ロールの管理`）が足りないときは対応が必要な点として表示する。変更は `dashboard_audit_logs` と、詳細監査ログが ON のギルドでは `tempvoice_settings_update` にも記録する |
| `/guilds/{id}/counters` | 統計カウンター（`/counter`）。ギルド全体の ON/OFF（既定 OFF）と更新間隔（10〜1440 分・最短 10 分）、登録済みカウンターの一覧（チャンネル・種類・テンプレート・▼現在値プレビュー・直近の名前/値/確認/編集時刻・エラー・自動停止・次の編集までの残り秒）と、**追加（最大 5 個・同じチャンネルは 1 個）・種類/テンプレートの編集・個別 ON/OFF・削除**。チャンネルを選ぶときは**そのチャンネル名が上書きされる警告**を出す（ボイスチャンネル推奨・カテゴリは選べない）。保存は CSRF・`write_guild_access()`・**`manage_guild` と `manage_channels`（チャンネルの管理）**（または管理者）・`revision`（同時編集の検出）を通し、Bot 起動中は `counters.check_channel` で Discord から取り直して種類と Bot の「チャンネルの管理」権限を確認する（Bot 未起動時はスナップショットの種類と `bot_can_manage_channels` で代用）。スナップショットに現在値が無いときは、最後に記録した値を「前回の値」として表示する。変更は `dashboard_audit_logs` と、詳細監査ログが ON のギルドでは `counter_admin_action` にも記録する |
| `/guilds/{id}/invites` | 招待トラッカー（`/invites`）。誰の招待コードで誰が参加したかを記録し、招待者ランキングと Fake・退出を集計する設定（既定 OFF）。ON/OFF・**ログ通知チャンネル（`@everyone` が閲覧できない非公開テキストのみ・未設定可・保存の直前に `channel.check_private` で再検証し、Bot 未起動時はスナップショットで fail-closed）**・**Fake 判定日数（1〜30 日）**・**新規アカウントの参考日数（0〜90 日・0 で無効）**、集計（記録・招待コード特定・バニティ・特定できない・在籍/退出/Fake・新規アカウント）、招待者ランキング（上位 20 人・在籍が多い順）、最近の参加記録（最大 20 件・判定の理由・状態・参考を表示）、**招待履歴のリセット**（参加記録だけを削除し、招待キャッシュと設定は残す。確認ダイアログ付き）。権限は Discord の `/invites` と同じ **`MANAGE_GUILD`**（または管理者）。CSRF・`write_guild_access()`・`revision` 楽観ロック付き。有効化（OFF→ON）のときは `invites.refresh_cache` で Bot 側の招待キャッシュを用意し、用意できなかったときは画面に警告を出す（Bot 未起動なら起動後に作られる）。変更は `dashboard_audit_logs`（`invites.update` / `invites.reset`）と、詳細監査ログが ON のギルドでは `invite_admin_action` にも記録する |
| `/guilds/{id}/tags` | カスタムタグ。登録済みの一覧（名前・本文・利用回数・更新日時）と、作成・本文の変更・削除。上書き・削除は Discord の `/tag` と同じく **登録者本人か「メッセージの管理」** だけ（管理者は可）。同じ名前を保存すると本文を置き換える。監査は `tag.update` / `tag.delete`（詳細監査ログが ON なら `tag_admin_action`） |
| `/guilds/{id}/autorespond` | キーワード自動応答（`/autorespond`）。ギルドごとの ON/OFF（既定 OFF）とクールダウン（0〜3600 秒にクランプ）、**除外ロール・除外チャンネル・許可ロール**（一覧があれば複数選択、無ければ ID のカンマ区切り）、ルールの一覧・**追加**（トリガー種別 exact / contains / startswith / regex・トリガー 100 文字まで・返信本文 1800 文字まで・有効フラグ）・**編集**・**削除**、**判定テスト**（一致/不一致・返信本文・この設定での動作を表示。入力した文章は保存しない）。正規表現は既存の NGワードの ReDoS 静的検査を通る安全な構文だけ登録できる。返信は Cog 側で `AllowedMentions.none()`（メンションは飛ばない）、1 メッセージ 1 回・クールダウン・除外/許可ロール・全体ドライラン（記録のみ）・NGワードとの競合回避は Bot 側で適用される。権限は Discord の `/autorespond` と同じ **`MANAGE_GUILD`（または管理者）**。変更は `revision` の楽観ロック（競合は 409）・CSRF・`write_guild_access()` 付きで、`dashboard_audit_logs`（`autoresponder.update` / `autoresponder.rule_add` / `autoresponder.rule_update` / `autoresponder.rule_remove`）と詳細監査ログ `autoresponder_admin_action` に記録する |
| `/guilds/{id}/giveaway` | 抽選。新しい順 25 件の一覧（景品・投稿先・参加者数・当選人数・締切・当選者・参加条件）と、**開始・開催中の編集（景品 / 当選人数 / 締切の延長）・すぐに締め切る・再抽選**。投稿・締切・結果発表・当選者 DM は `bot_bridge` の `giveaway.create` / `edit` / `end` / `reroll` で Bot 側の Cog が実行する（Bot 未起動なら理由を表示して実行しない）。権限は Discord のコマンドと同じ `MANAGE_GUILD` |
| `/guilds/{id}/event` | イベント募集（`/event`）。ギルドごとの ON/OFF（既定 OFF）・**既定の開始前リマインド（0〜1440 分・0 でなし）**・**タイムゾーン**（代表的な IANA 名から選択）、イベントの一覧（状態・開始・定員・参加/仮参加/キャンセル待ちの人数と参加者 ID・説明・リマインド分）、**新規作成フォーム**（タイトル・開始日時・定員（0 で無制限・1〜100 人）・リマインド・投稿先チャンネル（`bot_can_send` のテキストチャンネル）・説明）、各行の**受付を締め切る**（`POST /guilds/{id}/event/{event_id}/close`・`revision` 必須）・**中止する**（`.../cancel`・`revision` 必須・確認ダイアログ）・**リマインドを送る**（`.../remind`）。設定の保存は `POST /guilds/{id}/event`（`revision` 楽観ロック）、作成は `POST /guilds/{id}/event/create`。作成・締切・中止・リマインドは `bot_bridge` の `event.create` / `event.close` / `event.cancel` / `event.remind` で Bot 側の Cog が実行する（Bot 未起動なら理由を表示して実行しない）。権限は `MANAGE_GUILD`（または管理者）・CSRF・`write_guild_access()`・作成と操作の POST に IP 単位のレート制限（1 分 20 回）。変更は `dashboard_audit_logs`（`event.update` / `event.create` / `event.close` / `event.cancel` / `event.remind`）と詳細監査ログ `event_admin_action` に記録する |
| `/guilds/{id}/announce` | 定期アナウンス。**毎日／毎週・曜日・時刻・タイムゾーン**で作る（作成しただけでは OFF）。一覧には状態・投稿先・予定・次回・送信回数・前回のエラーを出し、本文・見出し・投稿先・時刻の変更、ON/OFF、テスト送信、削除ができる。時刻はアナウンスごとの IANA タイムゾーンで解釈し、夏時間も自動で反映する。送信は Embed＋メンション無効（`AllowedMentions.none()`）で、同じ回は二度投稿しない（冪等キー）。権限は `MANAGE_GUILD`。テスト送信は `bot_bridge` の `announce.test` |
| `/guilds/{id}/warn` | 警告ルール（警告の累積オート処置）。しきい値（1〜50 回）・対象期間（全期間 / 直近 N 日）・処置（タイムアウト / キック / BAN。タイムアウトは秒・分・時間で長さを指定）・理由を登録し、1 件ずつ変更・ON/OFF・削除できる（作成しただけでは OFF）。一覧には発動回数・最終発動・直近 10 件の発動（対象・しきい値・処置・結果・理由）を表示し、ドライラン中のときは実際の処置をしない旨を出す。権限は Discord の `/warnrule` と同じ **`MANAGE_GUILD`＋その処置の権限**（タイムアウトは「メンバーをタイムアウト」・キック・BAN はそれぞれ。自動処置は Bot の権限で実行されるため）。**画面の `disabled` も処置ごとの権限に合わせる**: 今の処置の権限が無いルールは、保存・ON/OFF・削除のボタンを無効にして必要な権限を注記するが（許可された処置へ保存し直せば有効になる）、**入力欄と処置を選ぶセレクト自体は「1 つでも扱える処置がある」限り無効にしない**（サーバー側は変更後の処置の権限で判定するため、既存のキック・BAN のルールをタイムアウトへ下げる変更は通る。フォームごと閉じるとこのダウングレードができない）。セレクト（追加フォームと 1 件ごとの編集フォームの両方）は、処置の選択肢ごとに権限の有無（`data-allowed`・「（権限なし）」表記・`disabled`）を出して権限のない処置を選べなくし、今の処置は未許可でも選択状態のまま表示する。編集フォームの保存ボタンは今の処置が未許可ならサーバー描画で無効にし、許可された処置へ変えた瞬間に JS（初期化・`change`）で有効にする（未変更のまま送信すると `action` が送られずサーバー側でも拒否される）。追加フォームは権限のある処置を初期選択にし、選択中の処置に応じて送信ボタンを切り替える（初期表示もサーバー側で正しく出す）。どの処置も扱えない利用者は入力欄・セレクトも無効のまま（追加フォームは `<select name="action">` 本体と追加ボタンも無効。サーバー側の権限チェックはそのまま残す）。変更・ON/OFF・削除は画面の `revision` を必須にし、欠落・不一致は「読み込み直してください」として拒否する。発動の記録は削除後も残る。**`uncertain`（結果不明）を画面から別のステータスへ書き換える機能は持たない**: `uncertain` のまま履歴に残し、運用者が Discord 側のタイムアウト・退出・BAN の状態と `/history` を確認して必要に応じて手動で対応する |
| `/guilds/{id}/backup` | バックアップ。保存済みの一覧（ID・種別・日時・ロール/チャンネル数・サイズ）・**今すぐ手動保存**・定期自動保存の ON/OFF と間隔（6〜720 時間）。復元は破壊的・オーナー限定なので置かず、`/backup restore` の案内を出す |

### 機能設定（コマンドでできる管理を画面でも）

`/logging`・`/filter`・`/levels`・`/starboard`・`/sticky`・`/stickyroles`・`/backup auto`・`/verify setup`・`/tempvoice setup`・`/counter`・`/tag`・`/autorespond`・`/giveaway`・`/event`・`/announce`・`/warnrule`・`/invites`・`/role temp` でできる設定・管理と読み取り専用の権限監査（`/audit`）を、上部タブの **「🧩 機能設定」** 配下の 21 画面（索引ページ `/features` を含む）から同じ `services/` の関数で変更できます（画面用の二重実装はしません）。

#### 公開の Web 認証ページ（`/verify/<token>`）

認証方式が `web` のパネルで発行した短命（10 分）・1 回限りのリンクで開く公開ページです（`GET` / `POST /verify/{token}`）。**ログインが必要**で、未ログインなら既存の Discord OAuth2 ログイン（`identify guilds` スコープ）へ `next` 付きで戻します。ログイン後の Discord ユーザー ID がトークンの宛先と一致しない場合は 403、署名・期限・保存行の照合に失敗した場合は 400 を返します。確認画面の「認証する」は CSRF（セッションの `csrf`）付きの POST で、`reserve_web_token()` が `claimed_at` で 1 件だけ予約し（同時送信は 1 件のみ）、`verify.web_complete` → `Verify.grant()` で付与直前の検証（危険な権限・階層・隔離・設定の世代）を通します。成功時は `finalize_web_token()` でそのトークンの行を削除し、失敗時は `release_web_token()` で予約を解放して同じ未期限リンクでの再試行を許します。リンクのトークンは HMAC-SHA256 署名で、DB には SHA-256 ハッシュだけを保存します。IP アドレス・端末情報は取得・保存しません。`Cache-Control: no-store` を付け、IP 単位のレート制限（1 分 30 回）を掛けます。

- **Bot 未起動時の保存**: 通常の設定は DB へ直接保存できるが、**認証パネル（Verify）の保存は Bot の接続が必要**（ロールの実在・階層・危険な権限をスナップショットで検証できず、fail-closed で拒否する）。
- **権限**: Discord のコマンドと同じにする。`/logging` `/levels`（報酬ロールを含む） `/starboard` `/sticky` の変更は **`ADMINISTRATOR` のみ**（監査ログの OFF・報酬ロールの追加・XP 条件の変更が権限昇格・証跡消去につながるため）。バックアップの一覧・手動保存・自動保存設定は `MANAGE_GUILD`。管理者でない `MANAGE_GUILD` 保持者には画面を表示するが、保存ボタンを無効化しサーバー側でも拒否する。 認証パネルは「サーバー管理」＋「ロールの管理」（または管理者）で保存でき、**認証ロールの変更は `ADMINISTRATOR` のみ**（OAuth から実行者のロール階層を検証できないため）。自動ボイスチャンネルは Bot の `/tempvoice setup` と同じく「チャンネルを管理」（または管理者）で保存できる。タグは **登録者本人か「メッセージの管理」**（管理者は可）だけが上書き・削除でき、抽選・定期アナウンスは Discord のコマンドと同じ **`MANAGE_GUILD`**（または管理者）で操作できる。統計カウンターは `/counter` と同じ **`MANAGE_GUILD`＋`MANAGE_CHANNELS`**（または管理者）で操作できる（Bot がチャンネル名を変えるため。Bot 未起動時のスナップショット検証では Bot の `manage_channels` も確認する）。招待トラッカーは `/invites` と同じ **`MANAGE_GUILD`**（または管理者）で操作できる。イベント募集も `/event` の設定・管理と同じ **`MANAGE_GUILD`**（または管理者）で操作できる（作成・締切・中止・リマインドは Bot 起動中のみ）。キーワード自動応答は `/autorespond` と同じ **`MANAGE_GUILD`**（または管理者）で操作できる。警告ルールの作成・変更・ON/OFF・削除も `MANAGE_GUILD`（または管理者）に加えて、**その処置と同じ権限**（タイムアウト = 「メンバーをタイムアウト」・キック = 「メンバーをキック」・BAN = 「メンバーをBAN」）が必要（自動処置は Bot の権限で動くため）。
- **書き込みの規約**: すべての POST で CSRF を確認し、`write_guild_access()`（キャッシュを使わず毎回 Discord へ問い合わせ）を通す。チャンネル・ロールは**保存の直前**に `bot_bridge` の最新スナップショットで再検証する（画面を開いてから権限やチャンネルの公開設定が変わっても、古い判定で保存しない）。AST テスト（`tests/test_manus_security.py`）が新規ルートの漏れを検査する。
- **非公開チャンネルの検証**: 監査ログの送信先は `private` が `True` のときだけ許可し、`None`・項目なし（確認不能）は拒否する（fail-closed）。ON にするときは未変更でも非公開かを確かめる。
- **スターボードの検証**: 転載元は公開（`private: false`）・非 NSFW（`nsfw: false`）・閲覧拒否者がいない（`restricted: false`）をすべて満たすものだけ。スナップショットが `nsfw` / `restricted` を持たない古い Bot では許可しない。
- **監査記録**: 変更は `dashboard_audit_logs` に記録し、詳細監査ログが ON のギルドでは**コマンドと同じ event_type**（`settings_update` / `level_admin_action` / `starboard_admin_action` / `sticky_admin_action` / `backup_settings_update` / `verify_settings_update` / `verify_panel_publish` / `verify_panel_delete` / `tempvoice_settings_update` / `tag_admin_action` / `giveaway_admin_action` / `announce_admin_action` / `warn_rule_admin_action` / `counter_admin_action` / `invite_admin_action` / `ngword_admin_action` / `autoresponder_admin_action` / `event_admin_action`）でも `audit_log_events` に残す。
- **Bot との連携**: ライブ状態が必要な操作は `bot_bridge.run_action(...)` で Bot 側（`main.web_action`）に依頼する。
  - `backup.create`: 手動バックアップ（Bot 未起動時はボタンを無効化して理由を表示）
  - `channel.check_private` / `starboard.check_source` / `sticky.check_channel` / `counters.check_channel`: 保存の直前に Discord から取り直してチャンネルの現在の状態を確認（取れないときはスナップショットで代用）
  - `levels.set_enabled`: ON/OFF を Cog の `apply_enabled_change()` で確定（ロック・キャッシュ・OFF 時の未確定 XP の破棄）
  - `sticky.sync` / `sticky.delete`: 貼り直しの予約・Discord 投稿の削除（`/sticky` と同じ処理。失敗したら登録を残して理由を表示）
  - `verify.publish` / `verify.delete`: 認証パネルの投稿・更新（同じチャンネルなら同じメッセージ）と削除（`/verify publish` / `/verify delete` と同じ処理。Bot 未起動時は理由を表示）
  - `verify.web_complete`: 公開の Web 認証ページの「認証する」から呼ぶ認証完了（`token_hash` を受け取り、Bot 側で実行者をメンバーとして取り直し、`grant()` の検証・隔離確認・ロック・冪等をそのまま通す）
  - `verify.bulk_approve` / `verify.bulk_reject` / `verify.pending_names`: 認証待ちの一括承認（`/verify bulk_approve` と同じ処理。Bot 側でも管理者を再確認）・一括却下（リンクを無効にするだけ）・一覧の表示名取得（DB には保存しない）
  - `giveaway.create` / `giveaway.edit` / `giveaway.end` / `giveaway.reroll`: 抽選の投稿・再描画・締切（結果発表・当選者 DM）・再抽選（`/giveaway` と同じ処理。対象が同じギルドの抽選かを確かめる）
  - `event.create` / `event.close` / `event.cancel` / `event.remind`: イベント募集の投稿・締切・中止・リマインド（`/event` と同じ処理。対象が同じギルドのイベントか、Web の `expected_revision` と `events.revision` の一致を確かめる）
  - `announce.test`: 定期アナウンスをいますぐ 1 回投稿（予定の回は消費しない）
  - `invites.refresh_cache`: 招待トラッカーを有効化（OFF→ON）したときに、Bot 側で現在の招待一覧をキャッシュする（Bot 未起動なら何もしない・保存は成功）
  - `config.changed`: レベル・固定メッセージの Cog キャッシュを破棄
  設定の保存自体は DB へ直接行うので、Bot 未起動でも（Discord 側の反映を除いて）可能。
- **キャッシュの破棄**: レベル・固定メッセージは Cog が 30 秒キャッシュを持つため、保存後に `config.changed` で Bot 側のキャッシュを捨てる（Bot 未起動なら何もしない）。

### アクセシビリティ（WCAG 2.1 / 2.2 AA を目標）

- **キーボード**: 先頭に「本文へスキップ」を置き、`<main id="main-content" tabindex="-1">` へ移動できる。フォーカスリングは 2px の `--accent`（ライト 5.63:1 / ダーク 9.01:1）で、アクセント色のボタンの上では `--ink` に切り替える。
- **色**: 文字は 4.5:1 以上、入力欄・表の見出し下の境界は 3:1 以上（`--field-line` / `--line-strong`）。`--badge-warn-ink` は 5.87:1、未保存表示は 5.99:1（ライト）／10.78:1（ダーク）。カードの外周（`--line`）は装飾として扱う。
- **操作**: 入力欄・ボタン・タブは 44px 以上。`search` / `time` / `email` / `url` も共通スタイルを通す。複数選択は `<details>` の検索付きチェックボックスで、`Ctrl` / `⌘` を知らなくても選べる。
- **表とグラフ**: すべての表を `.table-wrap` で囲み、狭い画面ではシグナル表などをカード型に積む。日別グラフは各柱にフォーカスでき、`aria-label` と「数値を表で見る」の表を併設する。
- **状態**: アラートは `role="status"` / `role="alert"`、現在地のタブは `aria-current="page"`。絵文字は読み上げない（`aria-hidden`）。エラーは上部のアラートに加え、該当フィールドへ `aria-invalid` と `.field-error` を出す。
- **モバイル**: `safe-area-inset`・`touch-action: manipulation`・`overscroll-behavior` を設定し、`backdrop-filter` は 768px 以上だけに限定する（低性能端末向け）。`prefers-reduced-motion` を尊重する。
- **回帰テスト**: `tests/test_web_a11y.py` がコントラスト・44px・スキップリンク・表のラップ・未定義 CSS クラス・生のバッククォート・`aria-current` の引用符・全画面と README / SPEC の同期を検査する。

### 設定画面の UX（人気 Bot の口コミを踏まえた点）

- **サーバー切り替えは上部の折りたたみ＋名前検索**。管理サーバーが多くても画面上部がチップで埋まらず、今開いているタブ（管理設定 / ウェルカム / ロールパネル / チケット / 統計 / ログ）を保ったまま移動できる。
- **概要はサーバー名検索と導入状態フィルタ**で目的のサーバーをすぐ絞れる。
- **厳しさ設定は説明つきのカード**で選ぶ（「標準は何が変わるか」がその場で分かる）。
- **お試し監視を先に使う**導線を明記（Wick の「誤検知が怖い」「設定が複雑」という不満への対策）。
- **保存前の確認ダイアログ**と、**送信ボタンの二重押し防止**、**未保存のまま離脱しようとしたときの警告**。
- 入力はサーバー側でも Bot と同じ検証（Heat しきい値の昇順・非負など）を通し、**ダッシュボードが受け付けた値は Bot がそのまま使える**。
- スマホ幅（375px 前後）ではカードが 1 列になり、表は `.table-wrap` で横スクロール（一部はカード型に積む）、操作ボタンは 44px 以上を確保。長いサーバー名・ユーザー名は省略表示し、横スクロールが出ないようにしている。

### チケットの会話ログ（Transcript）について

チケットを閉じると Markdown の会話ログがログチャンネルへ添付されます。**個人間の相談や通報内容が含まれる**ため、ログチャンネルはスタッフだけが見られる権限にしてください（Ticket Tool のレビューでも最頻出の設定ミスとして挙げられています）。ダッシュボードからの設定変更でも（⚙️ 管理設定・🎫 チケットのどちらからでも）、`@everyone` が閲覧できる公開チャンネルや閲覧権限を確認できないチャンネルは保存時に拒否します（Bot 側の `/setup` と同じ規則。送信の直前にも再確認し、公開に変わっていたら添付しません）。

## JSON API

認証は Cookie セッション。変更系は `GET /api/me` の `csrf` を `X-CSRF-Token` か JSON の `csrf` に付ける。変更系 API は本文を受けて CSRF を確認した**後**に Discord へ権限を問い合わせ直す（受信中の剥奪を古い認可のまま使わない）。プレビュー（`POST /api/guilds/{id}/welcome/preview`）は保存しないため、表示用の 60 秒キャッシュを使う。
設定・ウェルカムの `GET` は `revision`（未保存なら `absent`）と `updated_at` を返す。`PUT` は `revision` を受け取り、書き込みトランザクション内で最新値と照合して競合なら **409** を返す（`updated_at` をエイリアスとしても受け付ける）。画面のフォームも `revision` を必須で送り、競合時は入力値を保持した再送フォームを表示する。

| メソッド | パス | 内容 |
| --- | --- | --- |
| GET | `/api/me` | ログインユーザー・操作可能ギルド・`csrf` |
| GET | `/api/status` | Bot の実効 `ready`（鮮度切れは `stale: true`・`ready: false`）/ `snapshot_ready` / `stale` / `age_seconds` / `gateway_connected` / `latency_ms` / `updated_at` / `uptime_seconds` / ギルド数 |
| GET | `/api/guilds` | 操作可能ギルド（Bot 導入済みかのフラグ付き） |
| GET | `/api/guilds/{id}/settings` | 現在の設定 |
| PUT | `/api/guilds/{id}/settings` | 設定の部分更新（`preset` / `dry_run` / `log_channel_id` / `quarantine_role_id` / `admin_role_ids` / `exempt_role_ids` / `ephemeral_public_commands` / `thresholds` / `weights` / `decay_per_minute` / `ai_*`（AI 設定は管理者のみ）） |
| GET | `/api/guilds/{id}/welcome` | ウェルカム設定 |
| PUT | `/api/guilds/{id}/welcome` | ウェルカム設定の更新 |
| POST | `/api/guilds/{id}/welcome/preview` | メッセージをサンプルユーザーで展開したプレビュー |
| GET | `/api/guilds/{id}/analytics?days=30` | 統計（検知・処罰・チケット・利用状況・コマンド・Bot 状態） |
| POST | `/api/guilds/{id}/detections/{detection_id}/release` | 誤検知として解除（2 回目は 409） |
| GET | `/api/guilds/{id}/audit-logs` | 設定変更の監査ログ |

## 構成

```
web/
├── app.py            # FastAPI アプリ生成（create_app / lifespan / ミドルウェア / 共通エラーハンドラ / ルーター登録）
├── deps.py           # 実行時依存 WebDeps（セッション・認可 / CSRF / レート制限 / テンプレート描画・asset_version）
├── helpers.py        # 共通ヘルパー（定数 / 表示整形 / チャンネル検証 / 設定ペイロード変換 / asset_version）
├── route_helpers.py  # ルート間で共有する補助関数（設定比較 / 認可判定 / 監査記録の組み立て）
├── redirects.py      # 同一サイト内リダイレクト先の検証（_safe_redirect_url / _redirect）
├── log.py            # 共通ロガー（分割前と同じロガー名 web.app で出力し、既存のログ監視・テストと互換）
├── routes/           # 機能別 APIRouter（auth / overview / setup / settings / rolepanel / tickets / logs / logging /
│                     # engagement / counters / invites / filter / verify / tempvoice / tags / autorespond / giveaway / announce / warn / radar / features / antiraid / roles / audit）
├── auth.py           # Discord OAuth2 クライアント・session_id の署名 / ギルド権限フィルタ
├── config.py         # WebSettings（環境変数・Settings からの変換）
├── templates/        # base / login / overview / settings / welcome / rolepanel / tickets / analytics / logs
│                     # features（索引）/ logging / levels / starboard / sticky / backup / verify / tempvoice / tags /
│                     # autorespond / giveaway / event / announce / warn / radar / stickyroles / counters / invites / filter / roles / audit（機能設定の 21 画面）と verify_web（公開の Web 認証ページ）
│                     # （_feature_tabs.html = 機能設定のサブタブ、_role_multiselect.html = ロール/チャンネル選択の共通部品）
├── static/           # style.css（レスポンシブ・ダーク対応）/ theme-init.js / ui.js（テーマ・検索・サーバー切替）
│                     # charts.js（グラフ）/ forms.js（確認ダイアログ・未保存警告・コピー）/ settings.js / welcome.js
└── README.md

セッション本体の保存は [`services/sessions.py`](../services/sessions.py)（`web_sessions` / `app_meta`）。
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
- **200 ギルドでも Cookie が 300 バイト未満でログインが完走する**（サーバーサイドセッション）
- **ログアウトで DB のセッションも消える** / 期限切れは無視・掃除される / `SESSION_SECRET` 未設定でも再起動後に同じ Cookie が使える
- サーバー切り替え（折りたたみ＋検索）が現在のタブ（管理設定 / ウェルカム / ロールパネル / チケット / 統計 / ログ）を保つ
- 概要のサーバー検索・導入フィルタ・アイコン URL（アニメーションは gif）
- ログのキーワード検索と種別フィルタ
- 設定の用語集・未保存表示、統計の期間セグメントと比率バー
- Bot 未導入ギルドの招待 URL（Client ID・ギルド指定・管理者権限を要求しないこと）
- 権限のないギルドは 403
- CSRF なしの更新は 403、ありは成功して監査ログに残る
- しきい値の順序違反は 400、ロールの複数選択（配列）送信とカンマ区切り送信の両立
- ウェルカムのプレビュー展開
- 統計 API の件数（検知・チケット・コマンド成功率）
- 誤検知解除と 2 回目の 409
- プロキシ配下（`X-Forwarded-Proto: https` / `base_url=https://…`）でのログイン完走と Cookie 属性（`Secure` / `SameSite`）
- コールバックの失敗理由ごとのエラーコード（`state_missing` / `state_mismatch` / `token_exchange` / `discord_profile`）
- 一般コマンドの ephemeral 設定の保存（フォーム / API）
- AI モデレーション設定の保存（opt-in・AI のお試し監視・しきい値・除外チャンネル）と使用額の表示（管理者のみ・監査ログ対象）
- ロールパネル画面（一覧・状態の表示・タイトル/説明/モード/ロールの編集・削除・監査ログ・別ギルドのパネルを触れない）
- ロールパネルの権限拒否（配布ロールは管理者のみ・`@everyone`／`managed`／危険な権限／Bot より上位／存在しないロール／スナップショットなしを拒否・CSRF・権限剥奪後の再照会）
- チケット画面（パネル一覧・ログ保存先・サポートロールの編集・自動クローズ設定・監査ログ）
- チケットのログ保存先の拒否（公開チャンネル・音声・閲覧権限を確認できないチャンネル・存在しないチャンネル）
- サポートロールの拒否（`administrator`・`@everyone`・`managed`・存在しないロール・10 個超）と強い権限の警告
- ダークモードの初期適用スクリプト・3 択テーマ・`theme-color` の出力、CSS / JS の `?v=`（内容ハッシュ）
- 開発用ログインが既定で無効 / 明示時だけ有効
- `WEB_ENABLED` の既定 true、`main.py` の同時起動設定
- 機能設定の各画面（logging / filter / levels / starboard / sticky / backup / verify / tempvoice / counters / invites / roles / tags / autorespond / giveaway / announce / warn / radar）と索引 `/features`・`/antiraid` が開けること・タブが出ること・権限のないギルドは 403
- 招待トラッカーの設定保存（ON/OFF・ログ通知チャンネル・Fake 判定日数・新規アカウント日数・`revision` の照合）・非公開チャンネル以外の拒否・Bot 起動中のライブ確認（`channel.check_private`）と有効化時のキャッシュ準備（`invites.refresh_cache`）・集計/ランキング/最近の参加記録の表示・履歴リセット・CSRF なし 403・`MANAGE_GUILD` での操作
- 統計カウンターの設定保存（ON/OFF・更新間隔・`revision` の照合）・追加（最大 5 個・重複・種類/テンプレート/チャンネルの検証）・編集・個別 ON/OFF・削除・現在値プレビュー・CSRF なし 403・`MANAGE_GUILD` での操作・Bot 起動中のライブ確認（`counters.check_channel`）
- NGワードフィルタ画面（既定 OFF・設定の保存と監査・`revision` の 409・単語の一括追加と重複/拒否の案内・危険な正規表現の拒否・削除・判定テストが入力を保存しないこと・CSRF なし 403・権限のないギルド 403）
- Discord AutoMod 同期カード（既定 OFF・自動同期の保存と `revision` の 409・今すぐ同期/削除の Bot アクション呼び出し・Bot 未起動時の理由表示・スキップ理由/エラーの表示・CSRF なし 403・権限のないギルド 403・自動同期 ON 時の保存後の自動同期通知）
- 権限監査画面（`/guilds/{id}/audit`）: スコア・ランク・検出した問題・設定のヒントの表示、読み取り専用（POST は 405 で書き込みフォームが無い）、Bot のスナップショットが無いときの理由表示、古いスナップショット（90 秒超）の警告、管理者権限の実人数（`perm_audit.member_counts`）と失敗時のフォールバック、詳細監査ログの公開チャンネルの検出、権限のないギルドは 403・`MANAGE_GUILD` は閲覧可・未ログインはリダイレクト、機能設定の索引・タブからの導線
- タグの作成・本文変更・削除と、他人のタグを `manage_messages` なしで上書き・削除できないこと
- キーワード自動応答画面（既定 OFF・設定の保存と監査・`revision` の 409・除外/許可ロールと `@everyone` の拒否・ルールの追加/重複/危険な正規表現の拒否・編集・削除・判定テストが入力を保存しないこと・CSRF なし 403・権限のないギルド 403）
- 抽選の開始・編集・締切・再抽選（`bot_bridge` の操作呼び出しと監査記録）と、Bot 未起動時に実行しないこと
- 定期アナウンスの作成（既定 OFF）・ON/OFF・更新・削除・テスト送信と、タイムゾーン・投稿先の検証
- 警告ルールの作成（既定 OFF）・変更（`revision` の照合）・ON/OFF・削除と、しきい値・処置・タイムアウトの長さの検証・CSRF なし 403・`MANAGE_GUILD` ＋その処置の権限がなければ拒否されること
- 警告ルール画面の `disabled` が処置ごとの権限と一致すること（`MANAGE_GUILD` のみ＝全処置の保存・ON/OFF・削除と入力欄が無効で追加も不可、管理者＝すべて有効、`manage_guild`＋`moderate_members`＝タイムアウトの行だけ有効で追加も可能）。加えて、処置の権限を失った既存ルール（`manage_guild`＋`moderate_members` の管理者のキック・BAN の行）は入力欄とセレクトが有効・未許可の選択肢だけ無効・保存／ON/OFF／削除は無効で、BAN のまま保存すると拒否され（`action` を送らない送信も拒否）、タイムアウトへ変更して保存すると成功し再描画後は ON/OFF・削除も有効になること
- `logging` / `levels` / `starboard` / `sticky` の変更が管理者（`ADMINISTRATOR`）限定で、`MANAGE_GUILD` だけでは拒否されること（書き込みルート全部の CSRF なし 403 も含む）
- 監査ログの送信先が非公開のみ（公開・一覧にない ID は拒否）・CSRF なしは 403
- 報酬ロールが危険権限・`managed`・`@everyone`・Bot 階層・予約ロールを拒否すること
- スターボードの転載元が非公開・NSFW・閲覧制限・転載先自身を拒否すること
- 固定メッセージの登録・本文変更・一時停止/再開・解除（空の本文・VC は拒否）
- バックアップの一覧/設定と、作成が Bot 起動時だけ動くこと（操作ランナー）
- レベル・固定メッセージの保存後に `config.changed` で Bot のキャッシュ破棄を呼ぶこと

## 本番運用の注意

- `127.0.0.1` のまま、SSH トンネルかリバースプロキシ（HTTPS）経由で開く。直接インターネットへ公開しない。
- `SESSION_SECRET` を設定する（未設定でも DB と同じディレクトリの `.session_secret`＝既定 `data/.session_secret` に保存した鍵で再起動後も維持する。鍵ファイルを書けない環境は `app_meta` にフォールバックする。明示すると鍵の管理がしやすい。ローテーションとキー漏えい時の手順は [`docs/SECURITY_OPERATIONS.md`](../docs/SECURITY_OPERATIONS.md) 3 章）。
- セッションは `web_sessions` テーブルに保存される。`data/` の DB をバックアップすればログイン状態も復元できるが、漏えい時は `DELETE FROM web_sessions` で全セッションを無効化できる。
- `WEB_PUBLIC_URL`（例: `https://bot.tkit.fyi`）を設定する。未設定でも `DISCORD_REDIRECT_URI` のオリジンから導出するが、明示すると Cookie の `Secure` 判定と `/dashboard` の案内が確実になる。
- Discord Developer Portal の OAuth2 → Redirects に `DISCORD_REDIRECT_URI` と完全一致する URL を登録する。
- ログチャンネル（Transcript の送信先）はスタッフ限定にする。
- DB のバックアップは `services/database.backup_to()`（`VACUUM INTO`）を使う。
