# セキュリティ運用基準（SECURITY_OPERATIONS）

Moriq（`yuushi-labs/DiscordBot`）の Bot 本体・Web ダッシュボード・Raspberry Pi 上の運用を対象に、
**脅威モデル、秘密情報の管理・ローテーション・失効、インシデント発生時の初動・復旧・通知基準**を
一貫した運用基準としてまとめた文書です。SPEC 第 11 章 **#8（セキュリティ設計）** は 2026-12-18 に
本書をもって確定しました（[`SPEC.md`](../SPEC.md) 第 11.2 節）。

- 関連文書: [`README.md`](../README.md)（全体・セットアップ）／[`SPEC.md`](../SPEC.md)（仕様の正本）／
  [`web/README.md`](../web/README.md)（Web の認証・画面・API）／
  [`deploy/README.md`](../deploy/README.md)（導入・更新・バックアップ・監視）／
  [`deploy/REHEARSAL_LOG.md`](../deploy/REHEARSAL_LOG.md)（実機リハーサルの記録テンプレート）／
  [`.env.example`](../.env.example)（環境変数の一覧）／[`services/sessions.py`](../services/sessions.py)（セッションの暗号化）
- 本書は**コードとテストで裏付けられる範囲**を書いています。Raspberry Pi 実機での導入・更新・復旧の
  確認は自動テストの成功とは別物であり、実機で演習した結果は [`deploy/REHEARSAL_LOG.md`](../deploy/REHEARSAL_LOG.md)
  に記録します（テストの成功を実機実績として記録しない）。

---

## 1. 前提構成と信頼境界

### 1.1 動いている構成

| 項目 | 実際の構成（正本はコードと [`deploy/README.md`](../deploy/README.md)） |
| --- | --- |
| プロセス | `python main.py` 1 プロセス。Discord Bot と Web ダッシュボード（FastAPI / uvicorn）を同じイベントループで動かす |
| 実行ユーザー | `discordbot`（ログイン不可のシステムユーザー）。systemd ユニットで `NoNewPrivileges`・`ProtectSystem=strict`・`ProtectHome=read-only`・`CapabilityBoundingSet=` などの強化を付ける |
| リポジトリ | `/opt/discordbot`（`/update` と `deploy/auto-update.sh` のために実行ユーザーが書き込める。`/etc/systemd/system/` と `/etc/cron.d/` へは root 所有でコピーする） |
| 設定 | `/opt/discordbot/.env`（`0600`・Git 管理外・`.gitignore` 済み）。新しいキーは起動時と `/update` 後に `.env` へ自動追記される（キー名だけ表示し、値は表示しない） |
| データ | `/opt/discordbot/data/discordbot.db`（SQLite・WAL・`data/` は Git 管理外） |
| セッション鍵 | `SESSION_SECRET` があればそれを使用。未設定なら DB と同じディレクトリの `.session_secret`（既定 `data/.session_secret`・`0600`）に一度だけ生成して保存する（旧 `app_meta` の鍵はファイルへ移行し、削除を試みる。削除に失敗・中断した場合は DB に旧鍵が残ることがあるので、残っていないか確認する）。**ファイルを書き込めない環境（読み取り専用など）では `app_meta` に保存するフォールバック**があり、その場合だけ鍵が DB に含まれる（起動時に警告ログを残す） |
| バックアップ | `deploy/backup.sh` の `VACUUM INTO`。`data/backups/`（`0700`）に `0600` で 14 世代（既定 `KEEP=14`） |
| ログ | 標準出力・標準エラーを systemd が `/var/log/discordbot/discordbot.log` へ追記（`0750` のディレクトリ・`0640` のファイル）。logrotate で週次・8 世代（`copytruncate`）。`LOG_LEVEL` の既定は `INFO` |
| 死活監視 | `deploy/healthcheck.sh`＋cron（10 分おき）。`/etc/discordbot/healthcheck.env`（`0600`・秘密なし）、診断用の Cookie は別ファイル `healthcheck-cookie.env`（`0600`）で cron からは参照しない |
| Web の待ち受け | 既定 `127.0.0.1:8080`。外部へ出すときはリバースプロキシ（Cloudflare Tunnel など・HTTPS 終端）の後ろ。`X-Forwarded-*` を信頼する接続元は `WEB_FORWARDED_ALLOW_IPS`（既定 `127.0.0.1,::1`）に限定 |
| 外部サービス | Discord Gateway / REST API・Discord OAuth2、TypeSafe の Jev AI API（`JEV_API_KEY` を設定したときだけ・任意）、GitHub（`origin/main` の取得） |

### 1.2 役割と権限の線引き

| 役割 | できること（実装上の境界） |
| --- | --- |
| **Bot オーナー**（Discord アプリケーションのオーナー） | `@commands.is_owner()` の専用コマンド（`/cog load|unload|reload|list`・`/sync`・`/restart`・`/update`）だけ。Anti-Nuke 検知の DM 通知先。サーバー内のモデレーション権限とは別物 |
| **サーバー所有者・サーバー管理者**（Discord の所有者・`ADMINISTRATOR`・`MANAGE_GUILD`） | `/setup`（`manage_guild` 以上）、モデレーション（`member_is_moderator()`: `manage_guild` / `administrator` または管理者/Mod ロール）、誤検知解除 Button（`ensure_moderator()`: 同じ判定）。Web は OAuth のギルド一覧で `ADMINISTRATOR` / `MANAGE_GUILD` / オーナーのギルドだけを操作対象にする |
| **管理者/Mod ロール**（`guild_settings.admin_role_ids`） | `/warn` `/timeout` `/history` などモデレーションと検知ログの「誤検知として解除」Button。**`/setup`（全体設定）は `manage_guild` 以上に限られ、Mod ロールでは開けない**（ログの向き先や除外ロールを書き換えて検知を逃れるのを防ぐ） |
| **除外ロール**（`guild_settings.exempt_role_ids`） | アンチスパム（Heat）・JoinGate・AI モデレーション・`bot_guard`・警告エスカレーションの対象から外すための参照用ロール。**管理者権限の根拠にはしない**（`/help` の管理者表示にも使わない）。**防衛レーダーはこの共通設定を見ず、レーダー専用の `RadarSettings.exempt_role_ids`（`/radar` パネル・Web から設定）を処置前の対象判定に使う** |
| **Web にログインした人** | 自分の操作可能ギルドだけ。変更系（POST / PUT / PATCH / DELETE）は CSRF トークン必須、権限はキャッシュを使わず毎回 Discord へ問い合わせ直す。監査ログ・レベル・スターボード・固定メッセージの設定と、隔離ロール・ウェルカム自動付与ロール・ドライラン解除（隔離実発動）は `ADMINISTRATOR` のみ |
| **一般メンバー・匿名のインターネット** | ログイン前は `/login`・`/auth/login`・`/auth/callback`（と開発用ログインを明示有効にしたときの `/auth/dev`、`/auth/logout`、`/static/*`）にしか到達できない。未ログインの画面は `/login` へ 302、API は 401。IP 単位のレート制限あり（全体 600 回/分・認証系パス 20 回/分） |
| **ローカルの OS ユーザー・root** | 信頼する運用者。`discordbot` はリポジトリを書き換えられるため、systemd・cron・logrotate は root 所有で置き、中身を確認してからコピーする（[`deploy/README.md`](../deploy/README.md) 1 章） |

### 1.3 保護するデータと保存の形

| データ | 保存・保護の実装 |
| --- | --- |
| Bot トークン・OAuth クライアントシークレット・Jev API キー・開発用トークン | `.env` または環境変数だけ。コード・ログ・画面・API には出さない（`tests/test_structure.py` がハードコードされたトークン形式を検査し、`.env` の Git 除外と `.env.example` の存在も検査する） |
| Discord の OAuth アクセストークン | `web_sessions.access_token` に **AES-256-GCM（`enc:v2:`）** で保存。鍵は `SESSION_SECRET`（未設定なら DB と同じディレクトリの `.session_secret`＝既定 `data/.session_secret`、またはフォールバックの `app_meta`）とセッション行の `salt` から **HKDF-SHA256** でセッションごとに導出し、nonce は毎回 12 バイトの乱数、AAD に接頭辞と salt を束縛する。復号できない値は平文扱いせず無効（再ログイン）とする |
| ブラウザのセッション Cookie | `pickle_dashboard` は `s2.<session_id>.<HMAC-SHA256>` の約 90 バイト。HttpOnly・SameSite=Lax（HTTPS 公開時は Secure）・有効期限 12 時間。DB には `session_id` の SHA-256 ハッシュだけを保存する。改ざん・期限切れ・旧形式は無効。ログアウトで DB 行も削除 |
| CSRF トークン | セッションごとに `secrets.token_urlsafe(24)`。フォームの `csrf` またはヘッダ `X-CSRF-Token` で要求 |
| ギルド設定・検知・処罰・監査ログ | `data/discordbot.db`（ファイル権限と OS で保護）。詳細監査ログの**本文の保存は `record_content` が既定 OFF**（OFF ではメタ情報だけ）。保持日数 1〜30 日（既定 14 日）で自動削除 |
| バックアップ | DB の一貫スナップショット（`VACUUM INTO`）。`0700` のディレクトリに `0600`。DB と同じ機微情報を含むので、外付け保存先は他ユーザーから読めない場所にし、持ち出し得る媒体なら暗号化（LUKS など）を検討する（[`deploy/README.md`](../deploy/README.md) 4 章）。**通常、`SESSION_SECRET` 未設定時の鍵は DB と同じディレクトリの `.session_secret`（既定 `data/.session_secret`）にあり DB に含まれない**ため、DB だけが漏えいしてもアクセストークンを復号できない。ただし**鍵ファイルを書けない環境では `app_meta` に保存するフォールバック**があり、その DB の控えには暗号文と鍵の両方が含まれる（控えの管理を厳しくする）。また旧版から移行した際に **`app_meta` の削除が失敗・中断したり、削除前に取得した控え**にも鍵が含まれ得る（`backup.sh` の整合性検査は鍵の分離を確かめない）。移行後は `app_meta` の `session_secret` 行が残っていないか確認し、残っていれば削除する。逆に通常の DB 復元で鍵ファイル（または `SESSION_SECRET`）も失うと復元したセッションのトークンは復号できず、Web は全員再ログインになる（4.3） |
| ログ | アプリログは秘密値を出さない。Jev AI のデバッグ出力は `JEV_DEBUG_LOG`（と本文は `JEV_DEBUG_LOG_CONTENT`）を両方明示 ON にしたときだけローカルの標準出力（標準エラー経由でファイル）に出し、制御文字を除去して 1 行・240 文字に切る。Discord・Web・`ai_detections` には出さない |

---

## 2. 脅威モデル

「何を守るか（資産）／誰がどこから攻撃し得るか／何で防いでいるか／何が残るリスクか」を一覧にします。
対策は実装済みのものを書き、残余リスクは隠さず残します。

| # | 脅威 | 主な経路 | 実装済みの対策 | 残余リスク・前提 |
| --- | --- | --- | --- | --- |
| T1 | **Bot トークンの漏えい・乗っ取り** | `.env` の読み取り、バックアップやログの持ち出し、誤コミット、開発環境の侵害 | `.env` は `0600`・Git 管理外。起動時のログ・Embed に値を出さない。トークン形式のハードコードを構造テストで拒否。systemd で実行ユーザーを限定 | 実行ユーザーや root が奪われたら `.env` は読める。漏えいしたトークンは Discord Developer Portal で再生成するまで有効（手順は 3 章） |
| T2 | **OAuth クライアントシークレットの漏えい** | `.env`、Git 履歴、画面・ログへの混入 | 環境変数だけから読み、画面・API・テンプレートに出さない（[`web/README.md`](../web/README.md)）。 | Discord Developer Portal で再生成するまで有効。既存 Web セッションは有効期限（12 時間）まで残るため、必要なら `web_sessions` を削除する |
| T3 | **セッション秘密（`SESSION_SECRET` / `.session_secret`）の漏えい** | DB と同じディレクトリの `.session_secret` の持ち出し、バックアップ、プロセス環境のダンプ | `SESSION_SECRET` 未設定時の鍵は通常 DB の外の `0600` ファイル（DB と同じディレクトリの `.session_secret`）に置き、DB バックアップに含めない。鍵が変わると既存 Cookie と暗号化トークンはすべて無効になる（fail-closed） | 鍵ファイルを書けない環境では `app_meta` にフォールバックし、鍵が DB の控えに含まれる。DB と鍵ファイルの両方が同時に漏れると `web_sessions` のアクセストークンを復号できる。漏えいが疑われたら 3 章の手順で即時ローテーションする |
| T4 | **Web セッションの窃取・偽造・CSRF・XSS・クリックジャッキング** | Cookie の盗聴、XSS、外部サイトからの誘導、フォームの不正送信 | Cookie は短い署名付き ID だけ・HttpOnly・SameSite=Lax（HTTPS 公開時は Secure）・12 時間。OAuth の `state` は 10 分で照合。変更系は CSRF 必須。CSP は `script-src 'self'`・`style-src 'self'`（`'unsafe-inline'` なし）。`X-Frame-Options: DENY`・`X-Content-Type-Options: nosniff`・`Referrer-Policy: same-origin`・`Permissions-Policy`・HTTPS 時の HSTS。リダイレクトは同一サイト内の相対パスだけ（オープンリダイレクト対策）。本文 1MB 上限 | 端末自体がマルウェアに感染している場合は Cookie 窃取を防げない。リバースプロキシと TLS の設定は運用者の責任 |
| T5 | **権限昇格・危険ロールの付与** | ロールパネル・ウェルカム自動付与・隔離ロール・認証パネル・Web の設定からの `administrator` 付与や非公開チャンネル閲覧 | 危険権限（`administrator`・`manage_*`・処罰系など）とチャンネル権限の上書き（カテゴリ合成後）を保存時と付与直前に再検証し、危険なロールは配らない（`managed`・`@everyone`・Bot より上・実行者より上も拒否）。予約ロール（管理者/Mod・除外・隔離）と配布ロール（自動付与・パネル）の重なりを保存時に拒否。壊れたスナップショットは fail-closed | 新しい Discord 権限を追加するときは `services/tuning.py` の `DANGEROUS_ROLE_PERMISSIONS` を更新する運用ルール（コメントに明記） |
| T6 | **誤検知による誤処置** | スパム判定・AI 判定・レーダーの誤爆 | 導入直後の既定は**ドライラン ON**（`DEFAULT_DRY_RUN = True`）と AI 専用ドライラン既定 ON、防衛レーダーは**既定無効＋シャドウ運用**で自動キック/BAN なし。段階的処置（いきなり BAN しない）。処置の直前に設定・対象・権限を再確認。検知ログの「誤検知として解除」Button（1 回限り・危険度リセット・新しい検知があれば Discord 側の処置は自動解除しない）と Web からの検知解除 | ドライランを OFF にすると自動削除・タイムアウト等が動く。解除 Button を押せるのはモデレーターに限る |
| T7 | **内部破壊（Anti-Nuke）・不正な Bot 追加・Webhook 乱用** | 乗っ取られた管理者・侵害された Bot・許可外の追加 | Anti-Nuke は監査ログから検知して実行者を即時隔離・権限剥離し、Bot オーナーへ DM（＋設定があれば非公開ログチャンネル）。`bot_guard` は許可外 Bot の追加・外部 Bot/Webhook の投稿を検知し、実行者を特定できたときだけ処置（推測で処罰しない）。`administrator` の新規付与は 1 回で検知 | 正規の管理者の乗っ取りは、その管理者の権限の範囲では Discord 側の権限設定に従う。Bot オーナー・サーバー所有者への通知を見落とさない運用が必要 |
| T8 | **機密の漏えい（ログチャンネル・チケット Transcript）** | 公開チャンネルをログ送信先にしてしまう、設定後に公開へ変更される | ログチャンネルは `@everyone` が閲覧できない非公開テキストチャンネルだけを許可（設定時・`/setup` 選択時はチャンネルを取得して確認）。送信直前の確認は経路で異なり、**頻度の高い詳細監査ログ・検知ログは Bot の Gateway キャッシュにある権限で判定**し（`guild.get_channel()`＋`private_log_channel_problem()`。イベントごとの API 呼び出しを増やさないため）、**処罰ログ・チケット Transcript など頻度の低い送信は `fetch_channel()` で Discord から取り直して再確認**する（`fetch_private_log_channel()`）。公開・削除・確認不能なら送信を止め、詳細監査ログはサーバー所有者へ警告 DM（6 時間に 1 回まで）。チケット Transcript も同じ判定で、送れないときは作成者 DM へ | キャッシュ判定の経路（詳細監査ログ・検知ログ）は、Discord 側で公開に変更してから Gateway が権限変更を届けるまでの短い時間差の間は古い状態で判定し得る（REST 取り直しの経路はこの差が無い）。すでに送信済みの Embed は公開に変えても残る |
| T9 | **Jev AI API キーの悪用・コスト超過・本文の外部送信** | キー漏えい、ループによる多量呼び出し | ギルドごとの opt-in（既定 OFF）と AI ドライラン（既定 ON）。入力は ID を伏せて 600 字に圧縮（マスク・制限）、ローカル判定で何も検知しなかった投稿だけを送る。月次予算（既定 $4.70・毎月 17 日 00:00 UTC リセット）で仮予約→実精算し上限で自動停止、ギルド別レート制限（12 回/60 秒）、同時実行 2、タイムアウト 2.5 秒、連続エラー 3 回/120 秒でサーキットブレーカー。AI 単独の Kick/BAN なし | キーが漏れると第三者に利用され得るため、ローテーションを 3 章の手順で行う。予算の上限はアプリ側の防御で、TypeSafe 側の設定とは独立 |
| T10 | **Web の悪用・DoS** | 大量リクエスト、巨大な本文、認証の総当たり | IP 単位のレート制限（全体 600 回/分、`/login`・`/auth/*` は 20 回/分。`X-Forwarded-For` は信用せず uvicorn の proxy headers で解決した接続元を使用）、本文 1MB 上限（`MAX_BODY_BYTES`）、未ログインは `/login` と API 401。`DASHBOARD_DEV_TOKEN` は既定無効・16 文字未満は無効・非ループバック公開時は `DASHBOARD_DEV_TOKEN_ALLOW_REMOTE` が必要 | インターネットに直接公開すると層 3/4 の攻撃は受け得る。公開はリバースプロキシ（HTTPS）越しに限る。レート制限はプロセス内メモリなので再起動でリセットされる |
| T11 | **依存パッケージ・サプライチェーン** | 既知の脆弱性を含む依存の混入、更新の取り込み | `constraints.txt` で推移的依存まで固定（`pip install ... -c constraints.txt`）、CI の `pip-audit` を失敗条件で実行、CodeQL 解析、ruff・mypy・テスト。自動更新は `origin/main` の `--ff-only`、依存更新も `-c constraints.txt`、失敗時は元コミットへロールバック（無条件ロールバックはしない） | 依存の新規脆弱性は検出時点で対応が必要。自動更新を有効にしている場合、`origin/main` の内容は信頼の起点になる（リポジトリの書き込み権限を持つ人・トークンの保護が重要） |
| T12 | **物理・バックアップ・復旧** | SD カード故障、誤操作、ランサムウェア | 日次バックアップ（4:17・14 世代）＋更新前バックアップ、`VACUUM INTO` の一貫スナップショット、`quick_check`、`0600`・`0700`。復元手順は Bot を止め、控えを検証してから退避→差し替え→起動（`deploy/README.md` 4 章） | 同じ SD カード上のバックアップは故障で一緒に失われる（外付け保存先を推奨）。実機での復旧演習は未実施（[`deploy/REHEARSAL_LOG.md`](../deploy/REHEARSAL_LOG.md) に記録する） |
| T13 | **自動更新・自己更新の悪用** | 侵害されたコミットや差し替えられた依存の取り込み、`/update` の権限 | 自動デプロイは `origin/main` の `--ff-only`・未コミット変更があれば中止・成功時のみ再起動・失敗時のみ検証付きロールバック。`sudoers` は `systemctl restart discordbot` と `reset-failed` だけを許可（`sudo -n`）。`/restart` `/update` は Bot オーナー専用 | `/update` を動かすため実行ユーザーはリポジトリに書き込みできる（保護を強めたい場合は `ReadWritePaths` を `data` と `.venv` に絞り、更新を手動にする） |
| T14 | **秘密の用途混同・設定ミス** | `./.env` の権限漏れ、`WEB_HOST=0.0.0.0`、開発用ログインの有効化忘れ、ログの `record_content` ON | 起動時の警告ログ（`WEB_FORWARDED_ALLOW_IPS=*`・非ループバック待ち受け・`WEB_PUBLIC_URL` の資格情報）。`DASHBOARD_DEV_TOKEN` の既定無効。`.env.example` に各項目の説明。ログ本文は既定 OFF | 運用者が `.env` を編集した時点でしか気づけない項目がある。定例チェック（5 章）で確認する |

---

## 3. 秘密情報の一覧と管理

### 3.1 一覧

| 名前 | 用途 | 置き場所 | 漏えいしたときの影響 | ローテーションの効果 |
| --- | --- | --- | --- | --- |
| `DISCORD_TOKEN` | Bot の Discord 接続（特権インテント `members`・`message_content` を含む） | `.env`（`0600`） | サーバー内の読み取り・投稿・処罰・ロール操作など Bot 権限のすべて | Developer Portal で再生成すると旧トークンは直ちに無効 |
| `DISCORD_CLIENT_SECRET` | Web の Discord OAuth2 コード交換 | `.env`（`0600`） | 悪意あるアプリがログインコールバックを悪用し得る | 再生成で旧シークレットは無効。既存セッションは 12 時間まで残る |
| `SESSION_SECRET` | セッション Cookie の HMAC 署名鍵＋`web_sessions.access_token` の暗号鍵の導出元 | `.env`（`0600`）。未設定時は DB と同じディレクトリの `.session_secret`（既定 `data/.session_secret`・`0600`・自動生成。ファイルを書けない環境は `app_meta` にフォールバック） | Cookie の偽造・DB のアクセストークン復号 | 変更すると既存の全 Web セッションが無効になり、再ログインが必要（データは失われない） |
| `JEV_API_KEY` | TypeSafe の Jev AI モデレーション API（任意） | `.env`（`0600`） | 第三者による API 利用・課金 | 発行元で再発行・失効し `.env` を更新して再起動 |
| `DASHBOARD_DEV_TOKEN` | ローカル確認用の開発ログイン（既定は空＝無効） | `.env`（`0600`） | 16 文字以上かつ対象環境で有効なときだけログインを素通りできる | 空にするか別値へ変更して再起動（16 文字未満は自動で無効）。**発行済みの開発用セッション（`web_sessions.dev = 1`）は最大 12 時間残る**ため、必要なら (5) の手順で削除する |
| `DASHBOARD_DEV_TOKEN_ALLOW_REMOTE` | 公開 URL 配下・非ループバックでの開発ログインを明示許可するフラグ | `.env` | 有効時は開発トークンで公開側からログインできる | 削除して再起動（既定は無効） |
| `HEALTHCHECK_COOKIE` | `deploy/healthcheck.sh` が `/api/status` の `ready` を確認するための診断用 Cookie | `/etc/discordbot/healthcheck-cookie.env`（`0600`・cron からは参照しない） | そのセッションの範囲でダッシュボードを閲覧できる（12 時間で失効） | 再ログインして新しい Cookie に差し替える |
| Discord OAuth アクセストークン | Web セッションが Discord API を呼ぶためのトークン | `web_sessions.access_token`（`enc:v2:` で暗号化） | セッションの範囲で Discord の情報を読める | `web_sessions` の削除でローカルでは使えなくなる（Cookie も無効）。**Discord 側のトークン自体の失効は別途必要**（3.3 (6)） |
| `.session_secret` / `app_meta` の鍵 | `SESSION_SECRET` 未設定時の自動生成鍵 | DB と同じディレクトリの `.session_secret`（既定 `data/.session_secret`・`0600`）。旧版の `app_meta.session_secret` はファイルへ移行し削除を試みる（削除に失敗・中断した場合や移行前の控えには残り得る）。**ファイルを書けない環境では `app_meta` に保存するフォールバックがある**（その場合は DB の控えに鍵も含まれる） | `SESSION_SECRET` と同じ | ファイルを削除（または `app_meta` の行を削除）するか `SESSION_SECRET` を設定して再起動（全セッション無効） |

### 3.2 共通の管理ルール

- 秘密は**環境変数（`.env`）だけ**に置く。コード・テスト・ドキュメント・コミット履歴・ログ・Embed・画面・API に書かない。
  必要な変数は `.env.example` に**名前と説明だけ**を載せる。
- `.env` は実行ユーザー `discordbot` の `0600`。`data/`・バックアップ・`/etc/discordbot/*.env` も他のユーザーから読めない権限にする。
- `.env` を編集したら**必ず再起動**して読み直させる（`sudo systemctl restart discordbot`）。
  `/restart` はプロセスを入れ替えるため `.env` の再読み込みにもなるが、systemd 運用では `systemctl restart` が確実。
- `.env` を Git に上げていないか（`git status`／`git ls-files .env`）。もし上げてしまったら、**値を消すだけでは足りない**——該当の秘密を必ずローテーションする（履歴に残るため）。
- ローテーションしたときは、日時・対象・理由・実施者・確認結果をインシデント記録（4.5）または運用メモに残す。
  定期ローテーションの推奨は**年 1 回、または担当者・端末の変更時、漏えいの疑いがあるとき**（自動ローテーションは未実装）。
- **Web の鍵がどこにあるかを受取時に確かめる**: `SESSION_SECRET` が `.env` にあればそれが最優先。無ければ DB と同じディレクトリの `.session_secret`（`0600`）か、DB の `app_meta` の `session_secret` 行（フォールバック／旧版の残り）。`app_meta` に残っていれば、移行済みでも削除する。控えを持ち出す前に、その控えの DB に `session_secret` 行が残っていないか（旧世代の控えを含む）を確認する。

### 3.3 ローテーション手順

作業前に、必要ならサービスを止めて落ち着いて行います。どの作業でも、終わったら
`sudo systemctl status discordbot`・`tail -n 50 /var/log/discordbot/discordbot.log` で「ログインしました」を確認し、
`sudo -u discordbot /opt/discordbot/deploy/healthcheck.sh` を実行します。
**既定の実行（Cookie なし）が見るのは systemd の状態と `/login` の 200 で、Discord への接続（`/api/status` の `ready`）までは見ません**（[`deploy/README.md`](../deploy/README.md) 5 章）。`ready` まで確認するには、有効期限（12 時間）内の診断用 Cookie を別ファイルに用意して
`sudo -u discordbot /opt/discordbot/deploy/healthcheck.sh --env-file /etc/discordbot/healthcheck-cookie.env` を渡すか、
ダッシュボードへログインして `/api/status` の `ready: true` を見ます（Cookie が無い・切れているときは「ログインしました」と `/login` までが確認範囲です）。

#### (1) `DISCORD_TOKEN` をローテーションする（漏えい・定期）

1. 影響を把握する: 旧トークンは無効になる。Bot がサーバーから蹴られていないか確認する（Discord Developer Portal → Bot → Reset Token で再生成すると旧トークンは失効）。
2. Discord Developer Portal → **Bot → Reset Token**（`Reset Token`）で新しいトークンを得る。画面に表示された値をコピーする（再表示されない）。
3. Raspberry Pi で `.env` を更新する（値をチャットやログに貼らない）:
   ```bash
   sudo -u discordbot nano /opt/discordbot/.env    # DISCORD_TOKEN= の行を新しい値に
   sudo chmod 600 /opt/discordbot/.env
   sudo systemctl restart discordbot
   ```
4. 確認: `systemctl status discordbot` が active、ログに「ログインしました」、`deploy/healthcheck.sh`（既定は systemd と `/login` まで）が成功。`ready` まで見るには、診断用 Cookie を `--env-file` で渡した healthcheck か、ログイン後の `/api/status` を確認する（Cookie は 12 時間で切れる）。
5. 漏えいが疑われる場合は、待機中・自動更新中でも Discord の監査ログ（誰が何をしたか）、変更されたロール・チャンネル、`/var/log/discordbot/` を確認し、必要なら 4 章の初動を行う。
   OAuth クライアントシークレットが同じ場所で管理されている場合は、念のため (2) も実施する。

#### (2) `DISCORD_CLIENT_SECRET` をローテーションする

1. Discord Developer Portal → **OAuth2 → Client Secret → Reset Secret** で再生成する。
2. `.env` の `DISCORD_CLIENT_SECRET` を新しい値へ更新し、`sudo systemctl restart discordbot`。
3. 確認: ダッシュボードの `/login` → 「Discord でログイン」が `/auth/callback` を通って成功すること。
4. 漏えいが疑われる場合は、既存の Web セッションも失効させる（下の「Web セッションをすべて失効させる」）。

#### (3) `SESSION_SECRET` をローテーションする（全セッション失効を伴う）

1. 新しい鍵を生成する（32 文字以上）:
   ```bash
   python3 -c 'import secrets; print(secrets.token_urlsafe(48))'
   ```
2. `.env` の `SESSION_SECRET` を新しい値へ更新する（`SESSION_SECRET` を使っていなかった場合は、ここで明示設定に切り替わる）。
   DB と同じディレクトリの `.session_secret`（既定 `data/.session_secret`）や DB の `app_meta` に古い鍵が残っていても使われないが、混乱を避けるなら削除してよい。
3. `sudo systemctl restart discordbot`。
4. 影響: **既存の Cookie はすべて署名検証に失敗し、`web_sessions` のアクセストークンも新しい鍵では復号できないため、全員が再ログイン**する。
   DB の他のデータ（設定・監査ログ等）は消えない。必要なら明示的に `web_sessions` を空にする（下記）。
5. 確認: ダッシュボードに再ログインできること。

#### (4) `JEV_API_KEY` をローテーションする

1. TypeSafe の管理画面で使用中のキーを失効させ、新しいキーを発行する。
2. `.env` の `JEV_API_KEY` を新しい値へ更新し、`sudo systemctl restart discordbot`。
3. 確認: AI モデレーションを有効にしたギルドで `/ai`（または Web の該当画面）の状態と使用額が表示され、判定が動くこと。使っていない場合は `JEV_API_KEY=` を空にすれば AI は無効になる。

#### (5) `DASHBOARD_DEV_TOKEN` を無効化・ローテーションする

- 使い終わったら `.env` の `DASHBOARD_DEV_TOKEN=` を空にして再起動（既定で無効）。
- **トークンを空にしても、すでに発行済みの開発用セッション（`web_sessions.dev = 1`）は有効期限（最大 12 時間）まで残る**。漏えいを受けて無効化するときは、下の手順で開発用セッションも削除し、サービスを起動して失効を確認する（通常の Discord OAuth のセッションは残る）:

```bash
set -e
sudo systemctl stop discordbot
sudo -u discordbot python3 - <<'PY'
import sqlite3
con = sqlite3.connect("/opt/discordbot/data/discordbot.db")
with con:
    before = con.execute("SELECT COUNT(*) FROM web_sessions WHERE dev = 1").fetchone()[0]
    cur = con.execute("DELETE FROM web_sessions WHERE dev = 1")
if cur.rowcount != before:
    raise SystemExit(f"deleted {cur.rowcount} of {before} dev sessions; aborting")
print(f"deleted dev sessions: {cur.rowcount} (before={before})")
con.close()
PY
sudo systemctl start discordbot
```

`DB_PATH` を変えている場合はそのパスに読み替える。`set -e` により削除に失敗したとき・削除件数が削除前の件数と一致しないときは `raise SystemExit` で終了コードが非 0 になり、サービスを起動しない。全員をログアウトさせてよい場合は、下の (6) で `web_sessions` をすべて消す（通常の Web 利用者も再ログインになる）。
- 使う場合は 16 文字以上の値を設定し、ローカル（ループバック待ち受け・公開 URL なし）に限る。公開 URL 配下・非ループバックで有効にする `DASHBOARD_DEV_TOKEN_ALLOW_REMOTE` は緊急時以外は設定しない。
- 有効なまま残っていないか `.env` を定例確認する。

#### (6) Web セッションをすべて失効させる（Cookie と保存済みアクセストークンの無効化）

`SESSION_SECRET` を変えずに全員をログアウトさせたいとき（侵害されたセッションの一掃・OAuth シークレット漏えい時）。
この手順が行うのは**ローカルの `web_sessions` 行の削除**であり、Discord へのトークン失効要求ではない。Cookie は署名検証に使うセッション行が消えるため無効になり、保存済みアクセストークンも使えなくなる。
Raspberry Pi に `sqlite3` コマンドが入っていなくても動くよう、標準の Python（`sqlite3` モジュール）で削除する:

```bash
set -e
sudo systemctl stop discordbot
sudo -u discordbot python3 - <<'PY'
import sqlite3
con = sqlite3.connect("/opt/discordbot/data/discordbot.db")
with con:
    before = con.execute("SELECT COUNT(*) FROM web_sessions").fetchone()[0]
    cur = con.execute("DELETE FROM web_sessions")
if cur.rowcount != before:
    raise SystemExit(f"deleted {cur.rowcount} of {before}; aborting")
print(f"deleted web_sessions: {cur.rowcount} (before={before})")
con.close()
PY
sudo systemctl start discordbot
```

- `set -e` により削除に失敗したとき・削除件数が削除前の件数と一致しないときは `raise SystemExit` で終了コードが非 0 になり、サービスを起動しない（停止したまま原因を確認する）。`DB_PATH` を変えている場合はそのパスに読み替える。
- これは有効な `web_sessions` を消すだけで、設定・履歴・監査ログ・バックアップは消えない。
- **Discord 側のアクセストークン自体は失効しない**: 削除は Discord の OAuth2 トークン失効 API（`POST https://discord.com/api/v10/oauth2/token/revoke`）を呼ばない。**アクセストークンそのものが漏えいした疑いがある場合**は、このエンドポイントで失効させる（クライアント認証が必要）か、利用者に Discord の設定（認証済みアプリ）からアプリの認可を取り消してもらう。アプリ内のログアウトや削除件数の確認は Discord 側で失効した証拠にはならないので、失効は Discord 側で確かめる。あわせてクライアントシークレットが漏えいしていないか確認し、必要なら (2) を実施する。
- `SESSION_SECRET` をローテーションした場合も同じ効果になる（既存セッションは復号できない）。
- **削除前の DB の控えを同じ鍵で復元すると、削除した `web_sessions` の行が戻って Cookie が再び有効になる**（開発用トークンを無効にしただけでは防げない）。インシデント対応で控えを戻すときは 4.3 の「インシデントで DB の控えを戻すとき」に従う。

#### (7) `HEALTHCHECK_COOKIE` を更新する

- セッションの有効期限は 12 時間。切れたら 401 になるので、ダッシュボードへログインし直してブラウザの開発者ツール（Application → Cookies）から `pickle_dashboard` の新しい値を `/etc/discordbot/healthcheck-cookie.env`（`0600`）に書き、手元の診断で使う。cron の常時監視は Cookie なしの `/login` と systemd で回す（[`deploy/README.md`](../deploy/README.md) 5 章）。

---

## 4. インシデント対応（初動・復旧・通知）

### 4.1 対象とするインシデントの例

- Bot トークン・OAuth シークレット・`SESSION_SECRET`・`JEV_API_KEY`・`.env` の**漏えいまたは漏えいの疑い**（GitHub の外部検知・チャットへの貼り付け・端末紛失など）。
- Bot による**心当たりのない処置**（大量 BAN・削除・ロール作成・権限付与・Webhook 作成）、Bot の**参加・離脱**、見覚えのない Cog やコマンドの変更。
- ダッシュボードへの**心当たりのないログイン・設定変更**、詳細監査ログの警告（ログチャンネルが公開に変わった等）。
- **DB の破損・消失・復元不能な更新**、自動更新の失敗でロールバックできなかった状態。
- 依存の脆弱性（`pip-audit`・CodeQL・Dependabot 等の通知）、バックアップの連続失敗、SD カードの不調。

### 4.2 初動フロー（まず止める・記録する・漏らさない）

> 迷ったら「止めてから調べる」。無関係な部分は止めずに済むよう、影響範囲を先に見立てる。

1. **記録する（0〜5 分）**: 気づいた日時・気づいた経路・見えた症状をメモする（秘密値そのものはメモに書かない）。可能なら画面のスクリーンショット・ログの該当行の控えを残す。
2. **影響範囲の切り分け**:
   - 秘密の漏えい → どれ（`DISCORD_TOKEN` / OAuth シークレット / `SESSION_SECRET` / `JEV_API_KEY` / `.env` 全体）と、どこに露出したか。
   - 不審な操作 → どのギルド・どの実行者・いつから。Discord の監査ログと `/var/log/discordbot/discordbot.log`、DB の監査・検知・処罰履歴を見る。
3. **封じ込め（必要に応じて）**:
   - 動作を止める: `sudo systemctl stop discordbot`（Web も止まる。復旧手順を確認してから）。
   - 自動更新を一時停止: `sudo rm /etc/cron.d/discordbot-autoupdate`（手動 `/update` は残る。必要なら sudoers も外す）。
   - Web の公開を止める: リバースプロキシ／トンネルの入口を止める（または公開 URL を一時的に断つ）。
   - 漏えいした秘密を**先に失効・ローテーション**する（3.3 の該当手順）。特に Bot トークンは最優先。
   - 全 Web セッションを失効: `web_sessions` を削除（3.3 (6)）、または `SESSION_SECRET` をローテーション。アクセストークン自体が漏えいした場合は Discord 側の失効も行う（3.3 (6)）。
4. **証拠の保全**: ローテーションや上書きの前に、必要なら `data/discordbot.db` のバックアップと `/var/log/discordbot/*.log`・`journalctl -u discordbot` を別の場所へコピーする（コピーも `0600`・他のユーザーから読めない場所）。証拠保全より封じ込めを優先してよい。ログはアプリ仕様上 8 世代・週次で回るため、消える前に控える。
5. **復旧**: 秘密を新しくした状態で起動し、4.3 の確認を行う。
6. **通知**: 4.4 の基準で関係者へ伝える（秘密値は伝えない）。
7. **振り返り**: 原因・対応・再発防止を記録する（4.5）。再発防止にコード・テスト・手順の変更が要る場合は、同じ中身を PR にして残す。

### 4.3 復旧と確認

- **Bot の復旧**: `sudo systemctl reset-failed discordbot`（`start-limit-hit` のとき）→ `sudo systemctl start discordbot`。
  `systemctl status discordbot` が active、ログに「ログインしました」、`deploy/healthcheck.sh` が成功することを確認する（既定の healthcheck は systemd と `/login` まで。`ready` まで見るには 3.3 冒頭のとおり診断用 Cookie 付きで実行するか、ログイン後に `/api/status` を確認する）。
- **Web の復旧**: `/login` が 200、ログイン後に概要が表示され `/api/status` の `ready` が `true`（スナップショットが 90 秒以内・ゲートウェイ接続あり）。
- **権限・設定の点検**: 不審な操作があった場合は Discord の監査ログ、詳細監査ログ（`/logging status` や Web のログ画面）、`/history`、ロールの危険権限・隔離ロール・管理者/Mod ロール・除外ロールを確認する。必要ならサーバー構成バックアップ（`/backup`）や Discord のロール復元で戻す。
- **DB の復旧**: DB が壊れた・誤って消した場合は [`deploy/README.md`](../deploy/README.md) 4 章の手順（Bot を止める → 控えを `PRAGMA quick_check` で検証 → 現在の DB と WAL を退避 → 控えを `.restoring` に置いて差し替え → 起動 → ログ確認）。古い WAL を残したまま起動しない。
  - **インシデントで DB の控えを戻すとき**: 削除して失効させたセッションが控えに残っていると、同じ鍵のまま復元して Cookie が再び有効になる（開発用トークンを無効にしただけでは防げない）。**サービスを起動する前に**、復元した DB の `web_sessions` を削除する（3.3 (6) の Python スニペットを DB に対して実行する）か、`SESSION_SECRET` をローテーションする。DB の `PRAGMA quick_check` や `/api/status` の `ready` は失効が維持された証拠ではない。通常の障害復旧でログイン状態を保ちたい場合だけ、失効が必要なセッションが無いことを確認して鍵を戻す。
  - **Web のログイン状態（通常の復旧）**: DB の控えには `web_sessions` も含まれるが、暗号鍵は通常 DB の外（`.env` の `SESSION_SECRET`、または DB と同じディレクトリの `.session_secret`＝既定 `data/.session_secret`）にある。SD カード故障などで鍵も失うと新しい鍵が生成され、復元したセッションのアクセストークンは復号できないため、**Web の利用者は全員再ログイン**になる（設定・履歴・監査ログは戻る）。ログイン状態も戻したい場合は、DB の控えと組で鍵を安全に保全（`SESSION_SECRET` を別管理するか `.session_secret` を `0600` で控える）し、**サービスを起動する前に**同じ鍵を置く（起動後に置いた場合は `sudo systemctl restart discordbot` で読み込み直す）。鍵と DB を同じ媒体に置くと、その媒体が漏えいしたときにアクセストークンまで復号され得る点に注意する。
  - **鍵ファイルを書けない環境の例外・旧鍵の残り**: `services/sessions.py` の `resolve_secret()` は `.session_secret` の書き込みに失敗すると（OSError。起動時に警告ログを残す）、鍵を DB の `app_meta` に保存して起動を続ける。この場合、鍵は DB の控えに含まれ、復元した DB でも再利用される（DB の控えが漏えいしたときはアクセストークンも復号され得るため、控えの管理を厳しくする）。また旧版の鍵をファイルへ移行したときは `app_meta` の削除を試みるが、削除の失敗・中断や移行前の控えでは鍵が DB に残り得る。
- **秘密の再確認**: 漏えいした秘密が本当に失効したか（Developer Portal で旧トークンが拒否される、旧 Cookie が無効になる等）を実際に確かめる。古い値が `.env.example` やスクリプト・メモに残っていないかも見る。
- **監視を戻す**: 止めていた cron・sudoers・トンネルを元に戻し、healthcheck の cron が動いていることを確認する。

### 4.4 通知の基準

「誰に・いつ・何を」を決めておき、漏えいした秘密値や個人情報は通知文に書かない（場所・名前・日時だけ）。

| 区分 | 対象 | 期限の目安 |
| --- | --- | --- |
| **重大（Critical）** | プロジェクト責任者（ゆうし） | 初動と同時（できるだけ 1 時間以内）に第一報。分かっていること・不明なこと・いま止めたこと・次にやることを伝える。復旧後に最終報告 |
| **重大の対象** | 秘密の漏えい・漏えいの疑い、Bot/Web への不正アクセス、心当たりのない処置や権限変更、データ（DB・バックアップ・監査ログ）の漏えい・破損・復旧不能の恐れ、自動更新のロールバック不能 | — |
| **警告（Warning）** | プロジェクト責任者。影響を受けるギルドがある場合はその**サーバー所有者（または管理者）**へ、Discord の DM か非公開の管理チャンネルで | 24 時間以内（悪化中なら重大に上げる） |
| **警告の対象** | ログチャンネルが公開になった・送信を止めた（logging の `last_warning`／サーバー所有者への DM）、死活監視やバックアップの連続失敗、依存の脆弱性の検出、予期しない Bot の参加・退出 | — |
| **参考（Info）** | プロジェクト責任者（次回の定例確認でまとめて） | 定例（週次の確認時など） |
| **参考の対象** | 秘密の定期ローテーション完了、権限・除外ロールの変更、設定変更の監査記録 | — |

- **外部への連絡**: `JEV_API_KEY` の悪用は TypeSafe へ、Bot トークンの悪用で Discord 側の対応が要る場合は Discord のサポートへ、リポジトリに秘密を入れてしまった場合は GitHub の Secret scanning の案内に従う。連絡文には秘密値・個人情報を書かない。
- **ギルドへの通知**: 対象ギルドの利用者に影響する（誤 BAN・ログの露出・チケット Transcript の漏えい 等）と判断したら、サーバー所有者に事実と復旧状況を伝え、必要なら投稿で案内する。判断に迷うときはプロジェクト責任者に確認する。

### 4.5 インシデント記録（テンプレート）

インシデントのたびに 1 件ずつ記録し、同じ手順の改善に使います（PR・運用メモに残してよい。秘密値は書かない）。

```
- 記録番号 / 日時（発生・検知・封じ込め・復旧完了）:
- 検知のきっかけ（誰が・どう気づいたか）:
- 区分（重大 / 警告 / 参考）:
- 影響（対象サービス・ギルド・秘密・データの範囲）:
- 初動（止めたもの・失効させた秘密・保全した証拠）:
- 復旧（手順・使ったバックアップ・所要時間）:
- 通知（誰に・いつ・何を）:
- 原因（直接原因・根本原因）:
- 再発防止（コード・テスト・文書・運用の変更）:
- 未解決・残課題:
```

---

## 5. 定例の安全チェック（週次・月次）

- [ ] `.env` が `0600`・Git 管理外で、`DASHBOARD_DEV_TOKEN` が空（または意図して有効）である。
- [ ] `WEB_HOST=127.0.0.1`（またはリバースプロキシの後ろ）で、`WEB_FORWARDED_ALLOW_IPS` が限定されている。
- [ ] 詳細監査ログの送信先が非公開チャンネルのまま（警告 DM・`last_warning` が来ていない）。
- [ ] `LOG_LEVEL` と `/var/log/discordbot/*.log` の大きさ・回転（`logrotate`）に問題がない。
- [ ] バックアップが 14 世代以内で増えており、最新の控えが `PRAGMA quick_check` で `ok`（`deploy/README.md` の検証コマンド）。
- [ ] 死活監視の cron が動いており、失敗ログが続いていない。
- [ ] DB の控えと組で Web の暗号鍵を保全するか、復元時に全員再ログインになること（鍵ファイルを書けない環境では `app_meta` にフォールバックし鍵が DB に含まれること）を把握している（4.3）。
- [ ] CI の `pip-audit`・CodeQL・テストが緑（依存の既知脆弱性がない）。
- [ ] 管理者/Mod ロール・除外ロール・隔離ロール・自動付与ロールに不審な変更がない（Web のログ画面・`/history`・監査ログ）。
- [ ] 秘密の定期ローテーション時期（年 1 回・担当者や端末の変更時・漏えいの疑い時）を過ぎていない。
- [ ] 実機でのリハーサル（導入・更新・復元）を実施し、[`deploy/REHEARSAL_LOG.md`](../deploy/REHEARSAL_LOG.md) に記録がある（未実施なら未実施のままにする）。

---

## 6. 既知の残余リスク・未整備の項目（正直な記載）

- **実機演習は未実施**: 本書と `deploy/README.md` の手順は、Raspberry Pi 実機での導入・更新・バックアップ復元の演習結果をまだ持っていない。自動テスト（`tests/test_deploy_scripts.py` 等）はシェルスクリプトの挙動を一時リポジトリとモックで検証するもので、実機の systemd・Discord 接続・SD カードの挙動を保証しない。実施したら [`deploy/REHEARSAL_LOG.md`](../deploy/REHEARSAL_LOG.md) に記録する。
- **秘密のローテーションは手動**: 自動ローテーション・期限切れ通知の仕組みは無い。3.3 の手順を人手で行う。
- **レート制限はプロセス内メモリ**: Web のレート制限は単一プロセス前提で、再起動でリセットされる。大量の分散アクセスはリバースプロキシ側でも守る。
- **`SESSION_SECRET` 未設定時の鍵のフォールバック**: 通常は DB の外の `.session_secret`（0600）に生成するが、ファイルを書き込めない環境（読み取り専用など）では DB の `app_meta` に保存して起動を続ける。その場合、DB の控えには暗号文と鍵の両方が含まれる（鍵が DB に含まれない前提の記述・手順は当てはまらない）。
- **`/update` 用の書き込み権限**: 実行ユーザーがリポジトリに書き込める構成（`ReadWritePaths=/opt/discordbot`）は攻撃面を広げる。気になる場合は [`deploy/README.md`](../deploy/README.md) の「権限の前提」に従い、書き込み先を `data` と `.venv` に絞り、更新を手元（別マシン）で行う。
- **Discord 側の設定**: 特権インテント（`members`・`message_content`）は Discord Developer Portal で有効にしている前提。Developer Portal のアカウント保護（2 要素認証など）はアプリの外側で運用者が守る。
- **新しい依存の追加・新しい Discord 権限の追加**: `DANGEROUS_ROLE_PERMISSIONS` と `constraints.txt` の更新を忘れない（`pip-audit` とテストで一部は検出できるが、権限名の追加は自動検出できない）。
