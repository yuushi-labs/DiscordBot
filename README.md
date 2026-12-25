# Moriq

> 旧名: DiscordBot。リポジトリ名（`yuushi-labs/DiscordBot`）・内部クラス名・DB パス（`data/discordbot.db`）は互換性のため旧名のままです。

**yuushi-labs** のオールインワン Discord Bot（Python）＋ セルフホスト Web ダッシュボード。

## コンセプト

> これひとつで全て事足りる。

管理（モデレーション・ログ・権限管理）と荒らし対策（アンチスパム・レイド対策・自動処置）を柱に、サーバー運営に必要な機能をひとつの Bot にまとめることを目指します。Python 製で、Raspberry Pi 4B 上での常時稼働を想定しています。

## 特徴（決定済みの方針）

- **ハイブリッドコマンド** — スラッシュコマンドを基本に、`.!`（ドット＋エクスクラメーションマークの 2 文字）のプレフィックスコマンドとしても同じコマンドが使える（`hybrid_command` / `hybrid_group`）。例えば `.!help`、`.!cog reload <name>` のように打つ。
- **見やすく使いやすい UI** — `Embed` + `Button` + `Modal` を活用し、視認性と操作性を高める。
- **永続 UI** — Bot が再起動してもボタンが反応し続ける設計（Persistent Views）を必須とする。
- **オーナー専用コマンド** — Cogs の個別ロード・アンロード・リロード、コマンド同期、**`/restart`（Web も閉じて再起動）**、**`/update`（`git pull` → 必要なら `pip install` → 自動再起動）**。
- **Cogs 構成の可視化** — どのファイルにどの機能があり、どのコマンドがどのファイルに属するかを [`cogs/README.md`](cogs/README.md) に常に明記する。
- **レイヤー分離** — `cogs/` は Discord の UI（コマンド・View・Embed）だけ、判定・処置・設定・DB 操作は `services/` に分離し、Web ダッシュボードからも同じロジックを使う。
- **セルフホストで全機能無制限** — 人気 Bot で有料枠になっているチケットの担当（Claim）・Transcript・Anti-Nuke・統計・Web ダッシュボードを、追加料金なしで使える。
- **Web ダッシュボード同梱** — `python main.py` ひとつで Bot と管理画面が同時に起動。Discord OAuth2 でログインし、スマホからも設定・ログ・統計を操作できる。セッションはサーバー側（SQLite）に保存し、Cookie には短い ID だけを持つため**管理サーバーが多くてもログインが失敗しない**。**ダークモード**は「端末に合わせる／ダーク／ライト」の 3 択（OS 設定に追従）で、`/dashboard` から URL を案内。
- **AI モデレーション（Jev AI・任意）** — ローカル判定で何も検知しなかった投稿だけを TypeSafe の Jev AI で補助判定。サーバー単位の opt-in（既定 OFF）＋ AI 専用ドライラン（既定 ON）で、AI 単独の Kick / BAN は行わない。本文は ID を伏せて 600 字に圧縮し、月 $4.70（毎月 17 日 00:00 UTC リセット）の予算内でだけ動く。`/setup` Page 5・`/ai`・Web から設定でき、`JEV_API_KEY` 未設定なら無効。
- **NGワードフィルタ（任意）** — 単語・フレーズ・正規表現に一致する投稿を検知し、削除のみ／削除＋Heat加算（段階的処置）／削除＋警告を選べる。日本語の崩し書き（全角/半角・ゼロ幅文字・スペースや記号挟み・長音「ー」・カタカナ/ひらがな）を正規化してから照合し、コードブロック（閉じられていないものは末尾まで）・カスタム絵文字・メンションは対象外（インラインコードは判定）。ギルドごとの opt-in（既定 OFF）で、全体ドライラン中は記録だけ。危険な正規表現（後方参照・入れ子の繰り返し・隣り合う繰り返し・量指定子の過多）は登録時に拒否し、編集後の本文も判定する。単語・フレーズは **Discord 純正 AutoMod（KEYWORD ルール）への同期**にも対応（opt-in・既定 OFF・`/filter automod` と Web の「🤖 Discord AutoMod 同期」カード）。Bot が作成した専用ルールだけを更新・削除し、管理者が手動で作成した AutoMod ルールには触れない。正規表現・文字数超過・上限超過はスキップ理由と件数を記録し、除外の上限超過は切り詰めず失敗として理由を返す。ルールの有効/無効はフィルタの ON/OFF と全体ドライラン（ON の間は無効）に合わせる。`/filter` と Web の「🚫 NGワード」画面から設定でき、本文そのものは保存しない。
- **詳細監査ログの拡張イベント（既定 OFF）** — 詳細監査ログに **ボイス（入退室・移動・ミュート・画面共有）・スレッド／フォーラム・絵文字／スタンプ・招待・ニックネーム変更・予定イベント** を追加できる（`/logging categories` `/logging category` と Web の監査ログ画面のチェックボックスでギルドごとに opt-in）。既存のギルドは変更なしで挙動は変わらず、追加種別は既定で OFF。本文は保存せず、実行者は厳密一致した 1 件だけを採用し、複数候補・取得上限のときは理由を添えて「不明（未特定）」にする（招待は招待コードで照合、本人かモデレーターかを区別できない VC の移動・退出も推測せず未特定）。種別は保存時と送信直前に再確認し、アーカイブ済みなどでキャッシュに無いスレッドの更新・削除も raw イベントで拾う。Web の古いフォームは種別を上書きせず読み直しを促す。VC も監視除外に指定できる。 **（`/logging exclude` `/logging include` と Web の除外選択）**。
- **権限監査スコア（読み取り専用）** — サーバーのロール・チャンネル権限の上書き・基本設定（検証レベル・露骨なコンテンツフィルタ・2FA 要件）・Bot の権限と階層を診断し、**0〜100 点の安全度スコア・ランク（A〜D）・重大度付きの改善提案**を表示する（`/audit` `/audit permissions` と Web の「🔐 権限監査」画面）。`@everyone` の危険権限、`administrator` の過剰付与（ロール・人間の実人数・外部連携）、Bot の防御権限の不足、非公開ログチャンネルの公開などを検出し、Moriq の防御設定の設定漏れは減点せずヒントで案内する。**権限や設定は一切変更しない**（自動修正なし）。
- **自動ボイスチャンネル（Temp Voice）** — ハブの VC に入るだけで自分専用の VC ができ、部屋主はパネルからロック・非表示・人数制限・部屋名の変更・部屋主の譲渡・メンバーのキックができる。ギルドごとの opt-in（既定 OFF）で、1 人 1 部屋・同時部屋数の上限・カテゴリの 50 チャンネル上限を守り、空室は削除直前に人数を確かめて片付ける（`/tempvoice`・Web の「🧩 機能設定」から設定）。
- **キーワード自動応答（任意）** — メッセージに含まれるキーワード（完全一致 / 部分一致 / 前方一致 / 安全な正規表現）に一致したら定型文を自動で返信する（Step 3-⑫）。ギルドごとの opt-in（既定 OFF）で、Bot・Webhook・他 Bot は無視し、1 メッセージにつき最初に一致した 1 ルールだけが返信。同じルール・同じチャンネル／同じユーザーにクールダウン（既定 10 秒・0〜3600 秒にクランプ）。除外ロール・除外チャンネル（スレッドは親）・許可ロールに対応。返信は `AllowedMentions.none()` でメンションは飛ばず、`{user}` `{mention}` `{server}` `{channel}` の変数が使える。全体ドライラン中は送信せず記録のみ、NGワードに一致する投稿には返信しない。正規表現は既存の NGワードの ReDoS 静的検査を再利用し、危険な構文は登録できない。`/autorespond` と Web の「💬 自動応答」画面から設定できる。
- **イベント募集（RSVP・定員・キャンセル待ち・開始前リマインド）** — 参加ボタン付きのイベント募集を投稿する（Step 3-⑪ 第 1 弾）。ギルドごとの opt-in（既定 OFF）で、**参加 / 仮参加 / 取り消す** のボタンから参加を管理し、定員（0 で無制限・最大 100 人）に達した「参加」は**キャンセル待ち**に回して空きが出たら古い順に自動で繰り上がり、DM で知らせる。開始日時はギルドのタイムゾーン（既定 `Asia/Tokyo`）で解釈し、開始時刻を過ぎた募集は自動で締切、開始前リマインド（既定 15 分前・0 でなし）は参加者だけにメンションして 1 回だけ送る（`AllowedMentions` で参加者のみ）。`/event`（`create` / `list` / `edit` / `close` / `cancel` / `remind` / `status` / `toggle` / `reminder` / `timezone`）と Web の「📅 イベント募集」画面から管理でき、変更・作成・締切・中止・リマインドは主催者か `manage_guild` 権限、Web は `MANAGE_GUILD`＋CSRF＋`revision` 楽観ロック＋IP 単位のレート制限。中止は確認 Button（`view_states` で二重実行を防ぐ）。詳細監査ログは `event_admin_action`。Discord Scheduled Events への同時登録・TempVoice 連携・定期募集・チーム分けは第 2 弾（今回の範囲外）。
- **一般コマンドの返信を実行者だけに** — `/setup` か Web の設定で ON にすると、`/help` `/userinfo` `/tag` `/remind` などの返信が実行した人にだけ見える（`.!` プレフィックスは Discord の仕様上、通常表示）。

## 動作環境

| 項目 | 内容 |
| --- | --- |
| 言語 | Python 3.11 以上（想定） |
| ライブラリ | `discord.py` 2.x 系 / `fastapi` / `uvicorn` / `jinja2` / `httpx` |
| 稼働先 | Raspberry Pi 4B（常時稼働） |
| データ永続化 | SQLite（`.db` ファイルを `data/` ディレクトリ配下に保存。WAL モードで Bot と Web が同時に読み書き） |

## ドキュメント

| ドキュメント | 内容 |
| --- | --- |
| [`SPEC.md`](SPEC.md) | 仕様書。決定事項と未決定事項をまとめた正本 |
| [`AGENTS.md`](AGENTS.md) | 開発・実装ルール（AI エージェント・コントリビューター向け） |
| [`cogs/README.md`](cogs/README.md) | Cogs 機能・コマンド一覧カタログ（ファイル別の機能とコマンド所属） |
| [`services/README.md`](services/README.md) | ビジネスロジック・DB 操作層の一覧（Discord / Web 共通） |
| [`web/README.md`](web/README.md) | Web ダッシュボードの起動方法・OAuth2・画面・API・セキュリティ |
| [`deploy/README.md`](deploy/README.md) | Raspberry Pi での運用（systemd・ログのローテーション・バックアップ・死活監視・更新手順） |
| [`docs/SECURITY_OPERATIONS.md`](docs/SECURITY_OPERATIONS.md) | セキュリティ運用基準（脅威モデル・秘密情報の管理とローテーション・インシデントの初動／復旧／通知基準） |
| [`deploy/REHEARSAL_LOG.md`](deploy/REHEARSAL_LOG.md) | 実機リハーサル（初期導入・更新・バックアップ復元）の記録テンプレート（自動テストの成功は実機実績として書かない） |
| [`.agents/skills/discord-bot-dev/SKILL.md`](.agents/skills/discord-bot-dev/SKILL.md) | 実装スキル（規約・実装パターン・テスト） |
| [`LICENSE`](LICENSE) | ライセンス（All Rights Reserved） |

## ライセンス

**All Rights Reserved（無断利用禁止）**

Copyright (c) 2026 yuushi-labs. All rights reserved.

本リポジトリは公開されていますが、許可されているのは**コードの閲覧のみ**です。著作権者の事前の明示的な許可なく、利用・複製・改変・再配布・商用利用することを一切禁止します。詳細は [`LICENSE`](LICENSE) を参照してください。

## セットアップ（クイックスタート）

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt -c constraints.txt
cp .env.example .env   # DISCORD_TOKEN、必要なら DEV_GUILD_ID と OAuth2 の 4 項目を設定
python main.py         # Bot と Web ダッシュボード（http://127.0.0.1:8080）が同時に起動
```

- 開発用のテスト: `pip install -r requirements.txt -r requirements-dev.txt -c constraints.txt && python -m pytest -q`
- `.env.example` に新しい項目が増えたときは、`python main.py` での起動時と `/update` のあとに**不足しているキーだけ**を `.env` へ自動追記します（既存の値は変更しません。追加されたのはキー名だけログ・Embed に表示）。Web ダッシュボードだけを単体起動する場合はこの処理は行わず、プロセスの環境変数を使います。
- Lint / 整形: `python -m ruff check . && python -m ruff format --check .`
- Web ダッシュボードだけを起動: `uvicorn web.app:create_app --factory --host 127.0.0.1 --port 8080`
- スラッシュコマンドは `DEV_GUILD_ID` を設定した場合だけ起動時に即時同期します。設定しない新規環境では起動時に同期されないため、**Bot オーナーが初回に `.!sync` を実行**してコマンドを登録してください（以降の変更は `/sync` で同期）。

### Web ダッシュボードのログイン

1. Discord Developer Portal → OAuth2 でリダイレクト URL（例 `http://127.0.0.1:8080/auth/callback`）を登録。
2. `.env` に `DISCORD_CLIENT_ID` / `DISCORD_CLIENT_SECRET` / `DISCORD_REDIRECT_URI` / `SESSION_SECRET` を設定。
3. `python main.py` → `http://127.0.0.1:8080` を開き「Discord でログイン」。
4. 管理者（`ADMINISTRATOR`）またはサーバー管理（`MANAGE_GUILD`）権限を持つサーバーだけが表示・操作できます。

ローカルで Client ID を用意する前の画面確認は、`DASHBOARD_DEV_TOKEN` を明示的に設定したときだけ使える開発用ログインで行えます（既定は無効）。詳細は [`web/README.md`](web/README.md)。

## Raspberry Pi での運用（systemd・更新・バックアップ・監視）

常時稼働のための資産は [`deploy/`](deploy/README.md) にあります（`/opt/discordbot` に置く前提）。
詳しい手順・トラブルシュートは [`deploy/README.md`](deploy/README.md) を見てください。

| 目的 | ファイル | ひとこと |
| --- | --- | --- |
| 自動起動・自動再起動 | [`deploy/discordbot.service`](deploy/discordbot.service) | `.env` を読み、落ちたら 10 秒後に再起動。セキュリティ強化付き |
| ログのローテーション | [`deploy/logrotate-discordbot`](deploy/logrotate-discordbot) | `/var/log/discordbot/discordbot.log` を週次で（`copytruncate`） |
| DB のバックアップ | [`deploy/backup.sh`](deploy/backup.sh) | `VACUUM INTO` で Bot を止めずに一貫した複製（`quick_check` 付き・世代管理） |
| バックアップの自動実行 | [`deploy/backup-cron.example`](deploy/backup-cron.example) | 毎日 4:17 に 1 回 |
| 死活監視 | [`deploy/healthcheck.sh`](deploy/healthcheck.sh) | systemd の状態・`/login` の 200・`/api/status` の `ready` を確認 |
| 監視の自動実行 | [`deploy/healthcheck-cron.example`](deploy/healthcheck-cron.example) | 10 分おき。正常時は無言（`--quiet`） |

```bash
# 初回だけ（実行ユーザー・配置・venv・.env は deploy/README.md の手順どおりに）
# ログの置き場所を先に作る（StandardOutput=append: は起動時にファイルを開くため）
sudo install -d -o discordbot -g discordbot -m 750 /var/log/discordbot
sudo install -o discordbot -g discordbot -m 640 /dev/null /var/log/discordbot/discordbot.log
# systemd・logrotate・cron は root で動くので、root 所有でコピーする（コピー前に中身を確認）。
sudo install -o root -g root -m 644 /opt/discordbot/deploy/discordbot.service /etc/systemd/system/discordbot.service
sudo systemctl daemon-reload && sudo systemctl enable --now discordbot
sudo install -o root -g root -m 644 /opt/discordbot/deploy/logrotate-discordbot /etc/logrotate.d/discordbot
sudo install -o root -g root -m 644 /opt/discordbot/deploy/backup-cron.example /etc/cron.d/discordbot-backup
sudo install -o root -g root -m 644 /opt/discordbot/deploy/healthcheck-cron.example /etc/cron.d/discordbot-healthcheck

# ふだんの確認
systemctl status discordbot
journalctl -u discordbot -n 50 --no-pager
tail -f /var/log/discordbot/discordbot.log
```

- **更新**は Discord の `/update`（`git pull --ff-only` → 必要なら `pip install` → 自動再起動）か `/restart`。
  `main.py` は systemd 配下で**終了コード 42**（異常終了扱い）で終わって再起動させる設計なので、
  ユニットの `Restart=on-failure` と組で動きます。`/update` はリポジトリに書き込むため、
  ユニットは `ReadWritePaths=/opt/discordbot` を許可しています（リポジトリをサービスアカウントから
  書き込めない形にすれば、そのぶん攻撃面も狭くなります。更新は手で行う形になります）。
- **バックアップ**は `data/backups/`（0700・0600）に 14 世代。SD カード故障に備えるなら `BACKUP_DIR` を
  USB メモリや NAS に向けてください。復元は Bot を止め、控えを検証してから退避→差し替え→起動
  （手順は [`deploy/README.md`](deploy/README.md)）。
- **死活監視**の `/api/status` はログイン必須（未ログインは 401）です。Cookie 無しでは
  「Web が応答するか」、`HEALTHCHECK_COOKIE`（Cookie 名は `moriq_dashboard`）を渡すと
  「Bot が Discord につながっているか（`ready`）」まで見ます。`ready` は 20 秒ごとの状態更新の**鮮度**（90 秒を超えて途絶えたら `stale: true`・`ready: false`）とゲートウェイ接続を反映した実効値です。Cookie は 12 時間で切れるので、
  常時監視は systemd と `/login` で回し、Cookie は手元での診断向けです（0600 の env ファイルに置く）。
- **セキュリティの運用基準**（脅威モデル・秘密情報のローテーション・インシデントの初動／復旧／通知）は [`docs/SECURITY_OPERATIONS.md`](docs/SECURITY_OPERATIONS.md) にあります。実機での導入・更新・バックアップ復元の演習はまだ実施しておらず、記録先の [`deploy/REHEARSAL_LOG.md`](deploy/REHEARSAL_LOG.md) を用意しています（自動テストの成功は実機の実績とはみなしません）。

## 開発・CI

GitHub Actions（[`.github/workflows/ci.yml`](.github/workflows/ci.yml)）で、push（`main`・`fix/**`・`feature/**`）と Pull Request ごとに次を確かめます。

| ジョブ | 内容 | 失敗したとき |
| --- | --- | --- |
| `test (Python 3.11 / 3.12)` | `ruff check`・`ruff format --check`・`pytest -n auto --cov`（カバレッジの下限は `pyproject.toml` の `[tool.coverage.report] fail_under` で強制し、Python 3.11 / 3.12 の両方で判定。サマリと artifact にも保存） | CI が赤になる（ブランチ保護で必須にすればマージを止められる） |
| `typecheck (mypy)` | `mypy`（対象は `pyproject.toml` の `[tool.mypy]`。`services/`・`web/`・`cogs/`） | CI が赤になる（同上） |
| `依存の脆弱性（pip-audit）` | `pip-audit` で、入れた環境の依存を監査 | CI が赤になる（既知の脆弱性があれば止める） |

ローカルでは同じコマンドで確かめられます。

```bash
pip install -r requirements.txt -r requirements-dev.txt -c constraints.txt
ruff check . && ruff format --check .
python -m mypy                       # 型チェック（services/・web/・cogs/）
python -m pytest -q -n auto          # 並列でテスト
python -m pytest -q --cov            # カバレッジ（term-missing）
pip-audit                            # 入れた環境の依存を監査
```

- **依存バージョンの固定**: 直接依存は [`requirements.txt`](requirements.txt) / [`requirements-dev.txt`](requirements-dev.txt) に範囲付きで書き、推移的依存まで含めた解決済みのバージョンを [`constraints.txt`](constraints.txt) に固定します。`pip install` には必ず `-c constraints.txt` を付け、CI（`.github/workflows/ci.yml`）と Raspberry Pi 本番（`/update`・`deploy/auto-update.sh`）も同じ制約を使います。`constraints.txt` は `uv pip compile --universal --python-version 3.11 requirements.txt requirements-dev.txt --no-emit-package pip -o constraints.txt` で生成し、更新時は requirements*.txt と一緒にコミットします（手で書き換えない）。
- **型チェック**の対象は `pyproject.toml` の `[tool.mypy] files` で決めており、
  現在は `services/`・`web/`・`cogs/`（除外なしで型エラー 0 件）です。
  新しいファイルは自動で検査対象になります。
- **カバレッジ**は `--cov` で計測し、CI では `pyproject.toml` の `[tool.coverage.report] fail_under`
  （現在は **80%**・小数点以下も判定）を下回ったときに失敗します（実測は約 82.8%）。
  どこが未テストかは `term-missing` の列と `coverage.xml`（artifact）で見られます。
- SQLite の WAL・非同期テストの設定は `pyproject.toml`（`[tool.pytest.ini_options]`）にあります。

## ステータス

第 25 弾（チケットの自動クローズ — 無反応 N 時間で事前通知→猶予後にクローズ）、第 26 弾（Anti-Nuke 追加トリガー — Webhook 作成・削除 / Prune / 危険なロール権限の付与 / 招待削除 / サーバー設定変更の検知、既定は検知＋通知のみ）、第 27 弾（招待トラッカー）、第 28 弾（ボタン式ロールパネル・期限付きロール）、第 29 弾（NGワードの Discord 純正 AutoMod 同期）、第 30 弾（チケットの事前フォーム・Web ダッシュボードからの返信 — 既定 OFF）、第 35 弾（イベント募集 — 参加ボタン・定員とキャンセル待ちの自動繰上げ・開始前リマインド・既定 OFF）を実装済みです。

### 第 3 弾: UX 改良のポイント

人気 Bot（Ticket Tool / Carl-bot / MEE6 / ProBot / GiveawayBot / Wick など）のレビューで繰り返し挙がる不満を、機能と画面の両方で潰しました。

| 機能 | 改良 |
| --- | --- |
| チケット | **🙋 担当する（Claim）** を無料で標準搭載。Embed の担当者欄を即更新。終了時に **Markdown の会話ログ（Transcript）** を自動生成してログチャンネルへ添付。`@everyone` の閲覧を明示的に拒否し、1 人 1 件の連打を防止。**事前フォーム**（作成前に最大 5 問・既定は質問なし）と**Web ダッシュボードからのスタッフ返信**（opt-in・既定 OFF）にも対応 |
| ロールパネル | **📋 所持ロール確認**、単一選択（排他）モード、Bot のロール階層不足を「どこを直すか」まで案内（Carl-bot で最多の失敗原因） |
| ウェルカム | Embed タイトル・カラー、**ライブプレビュー**とテスト送信、自動付与ロールの階層警告 |
| 投票 | `█████░░░░░ 50% (3票)` のバー、**自分の投票を確認**、**投票を取り消す** |
| リマインダー | 通知先を **このチャンネル / DM** から選択（DM 失敗時はチャンネルへフォールバック）、通知に **+10分 / +1時間 / 完了** の永続ボタン |
| 抽選 | 参加者数・**当選確率**・相対時刻、**必須ロール**、開催中の **`/giveaway edit`**、**既当選者を除外**する再抽選、当選者への DM |
| タグ | `{user}` `{mention}` `{server}` `{channel}` の変数展開、一覧の Select からワンタップ表示、利用回数 |
| Embed | `/embed edit <message_id>` で投稿後に Modal で修正 |
| ヘルプ | キーワード検索（`query`）と `👑 オーナー` / `🛡️ 管理者` / `👤 全員` の権限バッジ |

### Web ダッシュボード

`python main.py` で Bot と同時に起動（`WEB_ENABLED=true` が既定）。Discord OAuth2 ログイン（セッションは `web_sessions` に保存し、Cookie は約 90 バイトの署名付き ID だけ）、操作可能ギルドだけの表示・403 制御、CSRF、設定変更の監査ログ、ウェルカムのライブプレビュー、**統計画面**（7 / 30 / 90 日の切替、日別検知・誤検知解除・処罰内訳・チケット担当者別・コマンド成功率・比率バー・稼働時間/レイテンシ）、検知ログからの**誤検知解除**に対応します。概要はサーバー名検索・導入状態フィルタ・アイコン付き、サーバー切替は折りたたみ＋検索式、ログはキーワード検索と種別フィルタ付きです。詳細は [`web/README.md`](web/README.md)。

### 第 2 弾の実用コマンド

| 機能 | コマンド | 永続 UI |
| --- | --- | --- |
| ジャンル別ページ制ヘルプ＋検索 | `/help [genre] [query]`（`.!help`） | 前へ / 目次 / 次へ Button＋ジャンル Select |
| ロールパネル | `/rolepanel create` `/rolepanel add` `/rolepanel remove` `/rolepanel list` | ロール Select（セレクト式）／ロールごとの Button（ボタン式・20 個まで）・表示更新 Button・所持ロール確認 Button |
| 期限付きロール | `/role temp status` `/role temp toggle` `/role temp add` `/role temp remove` `/role temp list` `/role temp maxdays` | なし（期限切れは 20 秒ごとのバックグラウンド処理で自動剥離） |
| ウェルカム＆自動ロール | `/welcome setup` `/welcome status` | プレビュー・テスト送信・ON/OFF Button |
| チケット | `/ticket panel` `/ticket add` `/ticket close` `/ticket status` `/ticket form` | 作成 Button・担当 Button・閉じる確認 Button・事前フォーム Modal |
| 投票・アンケート | `/poll` | 選択肢 5 つ＋確認・取消・締切 Button（リアルタイム集計） |
| リマインダー | `/remind set` `/remind list` `/remind cancel` | 通知メッセージのスヌーズ・完了 Button |
| カスタムタグ | `/tag set` `/tag get` `/tag list` `/tag delete` | 一覧の Select |
| キーワード自動応答 | `/autorespond status` `/autorespond toggle` `/autorespond add` `/autorespond remove` `/autorespond list` `/autorespond cooldown` `/autorespond exclude` `/autorespond allow` `/autorespond test` | — |
| AFK | `/afk [理由]` | — |
| 抽選 | `/giveaway start` `/giveaway list` `/giveaway end` `/giveaway edit` `/giveaway reroll` | 参加 Button（期限で自動抽選） |
| イベント募集 | `/event create` `/event list` `/event edit` `/event close` `/event cancel` `/event remind` `/event status` `/event toggle` `/event reminder` `/event timezone` | 参加 / 仮参加 / 取り消す Button・中止の確認 Button |
| サイコロ・選択・コイントス | `/dice` `/choose` `/coinflip` | — |
| Embed 作成・編集 | `/embed` `/embed edit` | Modal（入力フォーム） |
| 情報・統計 | `/userinfo` `/serverinfo` `/avatar` `/ping` | — |
| Web ダッシュボードの案内 | `/dashboard` | 公開 URL を開くリンク Button |


すべて `/` と `.!` の両方で動き、状態は SQLite（スキーマ v46・86 テーブル）に保存するため再起動後もボタン・リマインダー・抽選がそのまま動きます。実装の詳細とコマンド一覧は [`cogs/README.md`](cogs/README.md)、サービスとテーブルの対応は [`services/README.md`](services/README.md) を参照してください。既定値（プリセットの数値・しきい値など）は [`services/tuning.py`](services/tuning.py) に集約しており、SPEC 9.4 で確定しています（ギルド単位の上書きは `⚙️ 数値詳細(Modal)` や Web の設定画面から）。
