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
- **AI モデレーション（Jev AI・任意）** — ローカル判定で何も検知しなかった投稿だけを TypeSafe の Jev AI で補助判定。サーバー単位の opt-in（既定 OFF）＋ AI 専用ドライラン（既定 ON）で、AI 単独の Kick / BAN は行わない。本文は ID を伏せて 600 字に圧縮し、月 $4.70（毎月 17 日 00:00 UTC リセット）の予算内でだけ動く。`/setup` Step 5・`/ai`・Web から設定でき、`JEV_API_KEY` 未設定なら無効。
- **自動ボイスチャンネル（Temp Voice）** — ハブの VC に入るだけで自分専用の VC ができ、部屋主はパネルからロック・非表示・人数制限・部屋名の変更・部屋主の譲渡・メンバーのキックができる。ギルドごとの opt-in（既定 OFF）で、1 人 1 部屋・同時部屋数の上限・カテゴリの 50 チャンネル上限を守り、空室は削除直前に人数を確かめて片付ける（`/tempvoice`・Web の「🧩 機能設定」から設定）。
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
| [`.agents/skills/discord-bot-dev/SKILL.md`](.agents/skills/discord-bot-dev/SKILL.md) | 実装スキル（規約・実装パターン・テスト） |
| [`LICENSE`](LICENSE) | ライセンス（All Rights Reserved） |

## ライセンス

**All Rights Reserved（無断利用禁止）**

Copyright (c) 2026 yuushi-labs. All rights reserved.

本リポジトリは公開されていますが、許可されているのは**コードの閲覧のみ**です。著作権者の事前の明示的な許可なく、利用・複製・改変・再配布・商用利用することを一切禁止します。詳細は [`LICENSE`](LICENSE) を参照してください。

## セットアップ（クイックスタート）

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # DISCORD_TOKEN、必要なら DEV_GUILD_ID と OAuth2 の 4 項目を設定
python main.py         # Bot と Web ダッシュボード（http://127.0.0.1:8080）が同時に起動
```

- 開発用のテスト: `pip install -r requirements-dev.txt && python -m pytest -q`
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

## ステータス

第 1 弾（コア土台・オーナー Cog・`/setup` 日本語ウィザード・管理コマンド・Heat 式アンチスパム / JoinGate / `/panic` / Anti-Nuke）、第 2 弾（実用コマンド群）、第 3 弾（口コミを踏まえた UX 改良と Web ダッシュボード）、第 5 弾（OAuth 戻り修正・ダークモード・`/dashboard`・一般コマンドの ephemeral 設定・`/restart` `/update`）、第 6 弾（**サーバーサイドセッションによる OAuth 戻りの根本修正**・ダークモードのキャッシュ修正・ダッシュボード改善・全体バグ監査）、第 15 弾（認証パネル `verify`）、第 16 弾（自動ボイスチャンネル `tempvoice`）を実装済みです。

### 第 3 弾: UX 改良のポイント

人気 Bot（Ticket Tool / Carl-bot / MEE6 / ProBot / GiveawayBot / Wick など）のレビューで繰り返し挙がる不満を、機能と画面の両方で潰しました。

| 機能 | 改良 |
| --- | --- |
| チケット | **🙋 担当する（Claim）** を無料で標準搭載。Embed の担当者欄を即更新。終了時に **Markdown の会話ログ（Transcript）** を自動生成してログチャンネルへ添付。`@everyone` の閲覧を明示的に拒否し、1 人 1 件の連打を防止 |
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
| ロールパネル | `/rolepanel create` `/rolepanel add` `/rolepanel remove` `/rolepanel list` | ロール Select・表示更新 Button・所持ロール確認 Button |
| ウェルカム＆自動ロール | `/welcome setup` `/welcome status` | プレビュー・テスト送信・ON/OFF Button |
| チケット | `/ticket panel` `/ticket add` `/ticket close` `/ticket status` | 作成 Button・担当 Button・閉じる確認 Button |
| 投票・アンケート | `/poll` | 選択肢 5 つ＋確認・取消・締切 Button（リアルタイム集計） |
| リマインダー | `/remind set` `/remind list` `/remind cancel` | 通知メッセージのスヌーズ・完了 Button |
| カスタムタグ | `/tag set` `/tag get` `/tag list` `/tag delete` | 一覧の Select |
| AFK | `/afk [理由]` | — |
| 抽選 | `/giveaway start` `/giveaway list` `/giveaway end` `/giveaway edit` `/giveaway reroll` | 参加 Button（期限で自動抽選） |
| サイコロ・選択・コイントス | `/dice` `/choose` `/coinflip` | — |
| Embed 作成・編集 | `/embed` `/embed edit` | Modal（入力フォーム） |
| 情報・統計 | `/userinfo` `/serverinfo` `/avatar` `/ping` | — |
| Web ダッシュボードの案内 | `/dashboard` | 公開 URL を開くリンク Button |

すべて `/` と `.!` の両方で動き、状態は SQLite（スキーマ v19・42 テーブル）に保存するため再起動後もボタン・リマインダー・抽選がそのまま動きます。実装の詳細とコマンド一覧は [`cogs/README.md`](cogs/README.md)、サービスとテーブルの対応は [`services/README.md`](services/README.md) を参照してください。数値の暫定値は [`services/tuning.py`](services/tuning.py) に集約しており、SPEC 第 11 章の決定後に更新します。
